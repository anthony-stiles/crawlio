import { allowedValuesAt, sorted } from './support/AllowedValues';
import { ConfigDocument, JsonObject } from './support/ConfigDocument';
import { SCOPES } from './support/ConfigScopes';
import { ALL_OBJECT_INTEGRITIES, REJECTED_INTEGRITIES } from './support/ObjectIntegrityCases';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface IntegrityPair {
    readonly defaultsIntegrity: string;
    readonly tableIntegrity: string;
}

const INTEGRITY_PAIRS: IntegrityPair[] = ALL_OBJECT_INTEGRITIES.flatMap((defaultsIntegrity) => (
    ALL_OBJECT_INTEGRITIES.map((tableIntegrity) => ({ defaultsIntegrity, tableIntegrity }))
));

function documentWithIntegrity(pointer: string, integrity: string): JsonObject {
    return ConfigDocument.valid().set(pointer, integrity).build();
}

function documentWithIntegrities(defaultsIntegrity: string, tableIntegrity: string): JsonObject {
    return ConfigDocument.valid()
        .set('/defaults/integrity', defaultsIntegrity)
        .set('/tables/0/integrity', tableIntegrity)
        .build();
}

describe.each(SCOPES)('the integrity setting in $name', ({ path }) => {
    const integrityPointer = `${path}/integrity`;

    it('names exactly etag and sha256 as allowed when rejecting an unknown integrity', () => {
        const document = documentWithIntegrity(integrityPointer, 'md5');

        const allowedIntegrities = allowedValuesAt(document, integrityPointer);

        expect(allowedIntegrities).toEqual(sorted(ALL_OBJECT_INTEGRITIES));
    });

    it.each(REJECTED_INTEGRITIES)('blames nothing but the integrity for $description', ({ integrity }) => {
        const document = ConfigDocument.valid().set(integrityPointer, integrity).build();

        const errors = errorsOf(document);

        expect(errors.filter((error) => !error.startsWith(`${integrityPointer}: `))).toEqual([]);
    });
});

describe('the integrity setting in the defaults and in a table together', () => {
    it.each(INTEGRITY_PAIRS)('accepts $defaultsIntegrity in the defaults with $tableIntegrity in a table', ({ defaultsIntegrity, tableIntegrity }) => {
        const document = documentWithIntegrities(defaultsIntegrity, tableIntegrity);

        expectAccepted(document);
    });

    it('accepts an integrity in a table when the defaults set none', () => {
        const document = documentWithIntegrity('/tables/1/integrity', 'sha256');

        expectAccepted(document);
    });

    it('accepts an integrity in the defaults when no table sets one', () => {
        const document = documentWithIntegrity('/defaults/integrity', 'sha256');

        expectAccepted(document);
    });

    it('reports an invalid table integrity at the table when the defaults are valid', () => {
        const document = documentWithIntegrities('sha256', 'md5');

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/tables/0/integrity')]);
    });

    it('reports an invalid default integrity at the defaults when a table overrides it with a valid one', () => {
        const document = documentWithIntegrities('md5', 'sha256');

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/defaults/integrity')]);
    });

    it('reports an invalid integrity of a later table at that table', () => {
        const document = documentWithIntegrity('/tables/2/integrity', 'SHA256');

        expectErrorAt(document, '/tables/2/integrity');
    });

    it('reports every invalid integrity at its own pointer', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/integrity', 'md5')
            .set('/tables/0/integrity', 'crc32')
            .set('/tables/1/integrity', 'ETag')
            .build();

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt('/defaults/integrity'),
            errorAt('/tables/0/integrity'),
            errorAt('/tables/1/integrity')
        ]));
    });
});
