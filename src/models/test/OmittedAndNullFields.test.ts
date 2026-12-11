import { documentWith, documentWithout } from './support/ConfigDocument';
import { configOf, expectErrorAt } from './support/ValidationExpectations';

const OPTIONAL_FIELDS_THAT_REJECT_NULL: string[] = [
    '/sinks',
    '/sinks/1/filter/events',
    '/sinks/1/filter/origins',
    '/sinks/1/filter/modes',
    '/defaults/mode',
    '/defaults/timezone',
    '/defaults/partitionKeys',
    '/defaults/partitionKeys/0/pattern',
    '/defaults/partitionIndex',
    '/defaults/evolution',
    '/defaults/evolution/preset',
    '/defaults/evolution/overrides',
    '/defaults/evolution/bootstrap',
    '/defaults/inspection',
    '/defaults/inspection/parquetTailBytes',
    '/defaults/inspection/textHeadBytes',
    '/defaults/inspection/exactCountMaxBytes',
    '/defaults/removalGraceSeconds',
    '/defaults/reconcile',
    '/defaults/reconcile/lookbackHours',
    '/defaults/compatibility',
    '/defaults/integrity',
    '/tables/0/database',
    '/tables/0/mode',
    '/tables/0/timezone',
    '/tables/0/partitionKeys',
    '/tables/0/partitionIndex',
    '/tables/0/evolution',
    '/tables/0/inspection',
    '/tables/0/removalGraceSeconds',
    '/tables/0/reconcile',
    '/tables/0/compatibility',
    '/tables/0/integrity',
    '/tables/0/columns',
    '/tables/0/exclude',
    '/tables/1/format/delimiter',
    '/tables/1/format/headerLines',
    '/tables/1/format/compression',
    '/tables/2/format/compression'
];

describe('sinks that are omitted or empty', () => {
    it('keeps an explicit empty list as the opt-out from every sink', () => {
        const document = documentWith('/sinks', []);

        const config = configOf(document);

        expect(config.sinks).toStrictEqual([]);
    });

    it('leaves omitted sinks undefined instead of injecting the default log sink', () => {
        const document = documentWithout('/sinks');

        const config = configOf(document);

        expect(config.sinks).toBeUndefined();
        expect(config).not.toHaveProperty('sinks');
    });
});

describe('explicit null', () => {
    it.each(OPTIONAL_FIELDS_THAT_REJECT_NULL)('is rejected at %s', (pointer) => {
        const document = documentWith(pointer, null);

        expectErrorAt(document, pointer);
    });
});
