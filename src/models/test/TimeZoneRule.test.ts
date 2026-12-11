import { ConfigValidator } from '../src';
import { ConfigDocument, documentWith } from './support/ConfigDocument';
import { IANA_TIME_ZONE_NAMES } from './support/IanaTimeZoneNames';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface Scope {
    readonly name: string;
    readonly pointer: string;
}

interface RejectedTimeZone {
    readonly description: string;
    readonly name: string;
    readonly shownAs?: string;
}

const validator = new ConfigValidator();

const SCOPES: Scope[] = [
    { name: 'defaults', pointer: '/defaults/timezone' },
    { name: 'a table', pointer: '/tables/0/timezone' }
];

const IANA_NAMES: ReadonlySet<string> = new Set(IANA_TIME_ZONE_NAMES);

const MISCASED_NAMES: string[] = [...new Set(IANA_TIME_ZONE_NAMES.flatMap((name) => [name.toUpperCase(), name.toLowerCase()]))]
    .filter((name) => !IANA_NAMES.has(name));

const CANONICAL_NAMES: string[] = [
    'UTC',
    'America/Chicago',
    'Etc/UTC',
    'US/Eastern',
    'US/Central',
    'Asia/Kolkata',
    'Asia/Calcutta',
    'Europe/Kyiv',
    'Etc/GMT+5',
    'America/Argentina/Buenos_Aires',
    'America/Argentina/ComodRivadavia',
    'EST5EDT',
    'GMT',
    'Universal',
    'Zulu',
    'US/Pacific',
    'Europe/Kiev',
    'GMT0',
    'UCT',
    'Etc/GMT-14',
    'Etc/GMT+12',
    'Europe/Istanbul',
    'Asia/Ho_Chi_Minh',
    'America/Port-au-Prince'
];

const REJECTED_TIME_ZONES: RejectedTimeZone[] = [
    { description: 'a region name in lowercase', name: 'america/chicago' },
    { description: 'UTC in lowercase', name: 'utc' },
    { description: 'UTC in mixed case', name: 'Utc' },
    { description: 'an Etc offset zone in lowercase', name: 'etc/gmt+5' },
    { description: 'a legacy alias in lowercase', name: 'us/eastern' },
    { description: 'a legacy alias with an uppercase zone name', name: 'US/EASTERN' },
    { description: 'Etc/UTC with a lowercase T and C', name: 'Etc/Utc' },
    { description: 'GMT in mixed case', name: 'Gmt' },
    { description: 'an alias with an uppercase city', name: 'Asia/KOLKATA' },
    { description: 'a long alias with a lowercase R', name: 'America/Argentina/Comodrivadavia' },
    { description: 'a POSIX style zone in mixed case', name: 'Est5edt' },
    { description: 'a city that does not exist in a real region', name: 'America/Nowhere' },
    { description: 'a UTC offset with a colon', name: '+05:00' },
    { description: 'a UTC offset without a colon', name: '-0800' },
    { description: 'a GMT offset without a region', name: 'GMT+5' },
    { description: 'a region that does not exist', name: 'Mars/Olympus' },
    { description: 'a name with a leading space', name: ' UTC' },
    { description: 'a name with a trailing space', name: 'UTC ' },
    { description: 'a name the runtime does not know', name: 'Factory' },
    { description: 'a city in uppercase', name: 'America/CHICAGO' },
    { description: 'a whole region name in uppercase', name: 'AMERICA/CHICAGO' },
    { description: 'UTC with a lowercase letter in the middle', name: 'UTc' },
    { description: 'a UTC offset after the name', name: 'UTC+5' },
    { description: 'a UTC offset with minutes after the name', name: 'UTC+05:00' },
    { description: 'a negative GMT offset', name: 'GMT-8' },
    { description: 'the military letter for UTC', name: 'Z' },
    { description: 'an Etc offset beyond the last real zone to the east', name: 'Etc/GMT-15' },
    { description: 'an Etc offset beyond the last real zone to the west', name: 'Etc/GMT+13' },
    { description: 'an Etc zone that does not exist', name: 'Etc/Unknown' },
    { description: 'a database file that is not a zone', name: 'posixrules' },
    { description: 'the local zone placeholder', name: 'localtime' },
    { description: 'a name with a trailing line feed', name: 'UTC\n', shownAs: 'UTC\\n' },
    { description: 'a name with a leading line feed', name: '\nUTC', shownAs: '\\nUTC' },
    { description: 'a name with a trailing line separator', name: 'UTC\u2028', shownAs: 'UTC\\u2028' },
    { description: 'a name with a trailing next line character', name: 'UTC\u0085', shownAs: 'UTC\\u0085' },
    { description: 'a name with a trailing null character', name: 'UTC\u0000', shownAs: 'UTC\\u0000' },
    { description: 'a name with a trailing tab', name: 'UTC\t', shownAs: 'UTC\\t' },
    { description: 'a name with a trailing non-breaking space', name: 'UTC\u00a0' },
    { description: 'a name with a trailing lone surrogate', name: 'UTC\ud800', shownAs: 'UTC\\ud800' },
    { description: 'a name with a space after the slash', name: 'America/ Chicago' },
    { description: 'a name that climbs out of the zone directory', name: '../UTC' },
    { description: 'a name that climbs out of a region', name: 'America/../UTC' },
    { description: 'a name relative to the current directory', name: './UTC' },
    { description: 'an absolute path', name: '/UTC' },
    { description: 'a name with a doubled slash', name: 'America//Chicago' },
    { description: 'a name with a trailing slash', name: 'America/Chicago/' },
    { description: 'a region without a city', name: 'America/' },
    { description: 'a lone slash', name: '/', shownAs: '"/"' },
    { description: 'a lone dot', name: '.', shownAs: '"."' },
    { description: 'two dots', name: '..', shownAs: '".."' },
    { description: 'a name with a backslash', name: 'America\\Chicago', shownAs: 'America\\\\Chicago' },
    { description: 'UTC with a Cyrillic letter that looks like a Latin one', name: 'UT\u0421' },
    { description: 'a city with a dotted capital I', name: 'Europe/\u0130stanbul' },
    { description: 'a name of a thousand letters', name: 'A'.repeat(1000) },
    { description: 'a name of ten thousand slashes', name: '/'.repeat(10000), shownAs: '////' },
    { description: 'the POSIX directory copy of UTC', name: 'posix/UTC' },
    { description: 'the leap second directory copy of UTC', name: 'right/UTC' },
    { description: 'the POSIX directory copy of a region zone', name: 'posix/America/Chicago' },
    { description: 'the zone table file', name: 'zone.tab' },
    { description: 'the 1970 zone table file', name: 'zone1970.tab' },
    { description: 'the country table file', name: 'iso3166.tab' },
    { description: 'the compact source file', name: 'tzdata.zi' },
    { description: 'the leap seconds file', name: 'leapseconds' },
    { description: 'the version file', name: '+VERSION' },
    { description: 'a SystemV zone that the database no longer ships', name: 'SystemV/EST5' },
    { description: 'a zone the database removed', name: 'US/Pacific-New' },
    { description: 'a Canadian zone the database removed', name: 'Canada/East-Saskatchewan' },
    { description: 'a POSIX style UTC with an offset of zero', name: 'UTC0' },
    { description: 'an Etc offset with a leading zero', name: 'Etc/GMT+05' },
    { description: 'an Etc offset of zero with a sign and a leading zero', name: 'Etc/GMT+00' },
    { description: 'an Etc offset of three digits', name: 'Etc/GMT-014' },
    { description: 'an Etc offset with two signs', name: 'Etc/GMT+-5' },
    { description: 'an Etc offset after a space', name: 'Etc/GMT 5' },
    { description: 'a canonical region name with a trailing space', name: 'America/New_York ' },
    { description: 'a canonical region name with a leading space', name: ' America/New_York' },
    { description: 'a Kelvin sign in place of the K of Kolkata', name: 'Asia/\u212aolkata' },
    { description: 'a fullwidth UTC', name: '\uff35\uff34\uff23' },
    { description: 'a city with an accent that its name does not have', name: 'America/S\u00e3o_Paulo' },
    { description: 'a name with a trailing zero width space', name: 'UTC\u200b' },
    { description: 'a name with a leading byte order mark', name: '\ufeffUTC' }
];

function namesAcceptedAt(pointer: string, names: readonly string[]): string[] {
    return names.filter((name) => validator.validate(documentWith(pointer, name)).valid);
}

function namesRejectedAt(pointer: string, names: readonly string[]): string[] {
    return names.filter((name) => !validator.validate(documentWith(pointer, name)).valid);
}

describe.each(SCOPES)('time zone in $name', ({ pointer }) => {
    it.each(CANONICAL_NAMES)('accepts %s', (name) => {
        const document = documentWith(pointer, name);

        expectAccepted(document);
    });

    it.each(REJECTED_TIME_ZONES)('rejects $description', ({ name, shownAs }) => {
        const document = documentWith(pointer, name);

        expectErrorAt(document, pointer, shownAs ?? name);
    });

    it('accepts every zone and link name of the IANA database', () => {
        expect(namesRejectedAt(pointer, IANA_TIME_ZONE_NAMES)).toEqual([]);
    });

    it('accepts every time zone the runtime supports', () => {
        expect(namesRejectedAt(pointer, Intl.supportedValuesOf('timeZone'))).toEqual([]);
    });

    it('rejects every name of the IANA database written in uppercase or lowercase', () => {
        expect(namesAcceptedAt(pointer, MISCASED_NAMES)).toEqual([]);
    });
});

describe('time zones in several scopes', () => {
    it('reports the defaults and a table separately', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/timezone', 'utc')
            .set('/tables/2/timezone', 'Mars/Olympus')
            .build();

        expectErrorAt(document, '/defaults/timezone', 'utc');
        expectErrorAt(document, '/tables/2/timezone', 'Mars/Olympus');
    });

    it('reports only the table when its time zone is invalid and the default is valid', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/timezone', 'America/Chicago')
            .set('/tables/0/timezone', 'Mars/Olympus')
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/tables/0/timezone', 'Mars/Olympus')]);
    });

    it('reports only the defaults when a table overrides an invalid default with a valid one', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/timezone', 'Mars/Olympus')
            .set('/tables/0/timezone', 'America/Chicago')
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/defaults/timezone', 'Mars/Olympus')]);
    });

    it('reports the defaults first and then every table in order when all are invalid', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/timezone', 'utc')
            .set('/tables/2/timezone', 'Mars/Olympus')
            .set('/tables/0/timezone', 'america/chicago')
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt('/defaults/timezone', 'utc'),
            errorAt('/tables/0/timezone', 'america/chicago'),
            errorAt('/tables/2/timezone', 'Mars/Olympus')
        ]);
    });

    it('accepts a valid alias in a table that overrides a valid default', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/timezone', 'America/Chicago')
            .set('/tables/0/timezone', 'Asia/Calcutta')
            .build();

        expectAccepted(document);
    });
});
