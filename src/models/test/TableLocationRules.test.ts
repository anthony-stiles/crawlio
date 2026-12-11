import { JsonObject } from './support/ConfigDocument';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { verifyAcceptances, verifyRejections } from './support/CaseVerification';
import { lineBreaksIn } from './support/LineBreaks';
import { documentWithTables, parquetTable } from './support/TableDocuments';
import { errorAt, errorsOf, expectAccepted } from './support/ValidationExpectations';

interface NamedCharacter {
    readonly name: string;
    readonly character: string;
}

const LOCATION_POINTER = '/tables/0/location';
const LATER_LOCATION_POINTER = '/tables/1/location';
const LAKE_ROOT = 's3://example-lake/';
const ARCHIVE_ROOT = 's3://example-archive/';
const INVENTORY_IN_LAKE = 's3://example-lake/lake/inventory/';

function singleTableAt(location: string): JsonObject {
    return documentWithTables(parquetTable('inventory', location));
}

function twoTablesAt(first: string, second: string): JsonObject {
    return documentWithTables(parquetTable('first_table', first), parquetTable('second_table', second));
}

function singleTableExcluding(globs: string[]): JsonObject {
    return documentWithTables(parquetTable('inventory', INVENTORY_IN_LAKE, { exclude: globs }));
}

describe('table location shape', () => {
    const rejections: Rejection[] = [
        rejection('a prefix without a trailing slash', singleTableAt('s3://example-lake/data'), LOCATION_POINTER),
        rejection('a bucket without any slash', singleTableAt('s3://example-lake'), LOCATION_POINTER),
        rejection('an empty segment right after the bucket', singleTableAt('s3://example-lake//data/'), LOCATION_POINTER),
        rejection('an empty segment at the end', singleTableAt('s3://example-lake/data//'), LOCATION_POINTER),
        rejection('nothing but an empty segment after the bucket', singleTableAt('s3://example-lake//'), LOCATION_POINTER),
        rejection('a bucket root with an uppercase bucket', singleTableAt('s3://Example-Lake/'), LOCATION_POINTER),
        rejection('a bucket root with a two character bucket', singleTableAt('s3://ab/'), LOCATION_POINTER),
        rejection('a bucket root with a 64 character bucket', singleTableAt(`s3://${'a'.repeat(64)}/`), LOCATION_POINTER),
        rejection('a bucket root with a bucket starting with a hyphen', singleTableAt('s3://-example-lake/'), LOCATION_POINTER),
        rejection('a bucket root with a bucket ending with a hyphen', singleTableAt('s3://example-lake-/'), LOCATION_POINTER),
        rejection('a bucket root with an https scheme', singleTableAt('https://example-lake/'), LOCATION_POINTER),
        rejection('a bucket root with an s3a scheme', singleTableAt('s3a://example-lake/'), LOCATION_POINTER),
        rejection('a bucket root with a gs scheme', singleTableAt('gs://example-lake/'), LOCATION_POINTER)
    ];

    const acceptances: Acceptance[] = [
        acceptance('a bucket root', singleTableAt(LAKE_ROOT)),
        acceptance('a bucket root with a three character bucket', singleTableAt('s3://abc/')),
        acceptance('a bucket root with a 63 character bucket', singleTableAt(`s3://${'a'.repeat(63)}/`)),
        acceptance('a bucket root with dots in the bucket', singleTableAt('s3://example.lake.data/')),
        acceptance('a bucket root with digits in the bucket', singleTableAt('s3://1example-lake9/'))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('bucket root overlap', () => {
    const rejections: Rejection[] = [
        rejection('a bucket root followed by a prefix in the same bucket', twoTablesAt(LAKE_ROOT, INVENTORY_IN_LAKE), LATER_LOCATION_POINTER, 'overlap', LOCATION_POINTER),
        rejection('a prefix followed by the bucket root of the same bucket', twoTablesAt(INVENTORY_IN_LAKE, LAKE_ROOT), LATER_LOCATION_POINTER, 'overlap', LOCATION_POINTER),
        rejection('two identical bucket roots', twoTablesAt(LAKE_ROOT, LAKE_ROOT), LATER_LOCATION_POINTER, 'overlap', LOCATION_POINTER)
    ];

    const acceptances: Acceptance[] = [
        acceptance('a bucket root and a prefix in another bucket', twoTablesAt(LAKE_ROOT, `${ARCHIVE_ROOT}lake/inventory/`)),
        acceptance('a prefix and the bucket root of another bucket', twoTablesAt(`${ARCHIVE_ROOT}lake/inventory/`, LAKE_ROOT)),
        acceptance('two bucket roots in different buckets', twoTablesAt(LAKE_ROOT, ARCHIVE_ROOT)),
        acceptance('bucket roots where one bucket name starts with the other', twoTablesAt(LAKE_ROOT, 's3://example-lake-archive/')),
        acceptance('bucket roots where the longer bucket name comes first', twoTablesAt('s3://example-lake-archive/', LAKE_ROOT)),
        acceptance('bucket roots that differ only by a dot and a hyphen', twoTablesAt('s3://example.lake/', LAKE_ROOT))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('exclude globs', () => {
    const rejections: Rejection[] = [
        rejection('an absolute glob', singleTableExcluding(['/tmp/*.csv']), '/tables/0/exclude/0'),
        rejection('a lone slash', singleTableExcluding(['/']), '/tables/0/exclude/0'),
        rejection('an absolute glob after a relative one', singleTableExcluding(['**/_SUCCESS', '/tmp/*.csv']), '/tables/0/exclude/1'),
        rejection('an empty glob after a relative one', singleTableExcluding(['*.crc', '']), '/tables/0/exclude/1')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a recursive glob', singleTableExcluding(['**/_SUCCESS'])),
        acceptance('a glob below a directory', singleTableExcluding(['tmp/*'])),
        acceptance('a glob on a file extension', singleTableExcluding(['*.crc'])),
        acceptance('several relative globs', singleTableExcluding(['**/_SUCCESS', 'tmp/*', '*.crc']))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('exclude glob spelling', () => {
    const rejections: Rejection[] = [
        rejection('a doubled leading slash', singleTableExcluding(['//x']), '/tables/0/exclude/0'),
        rejection('a leading slash followed by a space', singleTableExcluding(['/ x']), '/tables/0/exclude/0'),
        rejection('a leading slash followed by non-ASCII letters', singleTableExcluding(['/日本語']), '/tables/0/exclude/0'),
        rejection('a leading slash followed by an emoji', singleTableExcluding(['/\u{1F600}']), '/tables/0/exclude/0'),
        rejection('a leading slash followed by a wildcard', singleTableExcluding(['/*']), '/tables/0/exclude/0'),
        rejection('a leading slash after several valid globs', singleTableExcluding(['a', 'b', 'c', '/d']), '/tables/0/exclude/3')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a current directory prefix', singleTableExcluding(['./x'])),
        acceptance('a parent directory prefix', singleTableExcluding(['../x'])),
        acceptance('a space before the slash', singleTableExcluding([' /x'])),
        acceptance('a leading line feed before the slash', singleTableExcluding(['\n/x'])),
        acceptance('a backslash in front', singleTableExcluding(['\\x'])),
        acceptance('two backslashes in front', singleTableExcluding(['\\\\x'])),
        acceptance('a lone wildcard', singleTableExcluding(['*'])),
        acceptance('a lone recursive wildcard', singleTableExcluding(['**'])),
        acceptance('a lone dot', singleTableExcluding(['.'])),
        acceptance('a glob with accented letters', singleTableExcluding(['données/*.csv'])),
        acceptance('a glob with Japanese letters', singleTableExcluding(['**/ファイル*.txt'])),
        acceptance('a glob starting with an emoji', singleTableExcluding(['\u{1F600}*'])),
        acceptance('the same glob twice', singleTableExcluding(['**/*.tmp', '**/*.tmp'])),
        acceptance('no globs at all', singleTableExcluding([]))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('bucket root overlap reporting', () => {
    it('reports a bucket root followed by a prefix once with both locations', () => {
        const document = twoTablesAt(LAKE_ROOT, INVENTORY_IN_LAKE);

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(LATER_LOCATION_POINTER, 'overlaps', LOCATION_POINTER, LAKE_ROOT, INVENTORY_IN_LAKE)]);
    });

    it('reports a prefix followed by its bucket root once with both locations', () => {
        const document = twoTablesAt(INVENTORY_IN_LAKE, LAKE_ROOT);

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(LATER_LOCATION_POINTER, 'overlaps', LOCATION_POINTER, LAKE_ROOT, INVENTORY_IN_LAKE)]);
    });

    it('reports two identical bucket roots once at the later table', () => {
        const document = twoTablesAt(LAKE_ROOT, LAKE_ROOT);

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(LATER_LOCATION_POINTER, 'overlaps', LOCATION_POINTER, LAKE_ROOT)]);
    });

    it('cites the table in the same bucket and not the root of another bucket', () => {
        const document = documentWithTables(
            parquetTable('lake_root', LAKE_ROOT),
            parquetTable('archive_root', ARCHIVE_ROOT),
            parquetTable('archive_inventory', `${ARCHIVE_ROOT}lake/inventory/`)
        );

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/tables/2/location', 'overlaps', '/tables/1/location', ARCHIVE_ROOT)]);
    });

    it('accepts the bucket roots of many different buckets', () => {
        const document = documentWithTables(
            parquetTable('first_table', LAKE_ROOT),
            parquetTable('second_table', ARCHIVE_ROOT),
            parquetTable('third_table', 's3://example-staging/')
        );

        expectAccepted(document);
    });
});

describe('overlap messages for prefixes that contain line breaks', () => {
    const lineBreakCharacters: NamedCharacter[] = [
        { name: 'a line feed', character: '\n' },
        { name: 'a carriage return', character: '\r' },
        { name: 'a vertical tab', character: '\u000b' },
        { name: 'a form feed', character: '\u000c' },
        { name: 'a file separator', character: '\u001c' },
        { name: 'a next line character', character: '\u0085' },
        { name: 'a line separator', character: '\u2028' },
        { name: 'a paragraph separator', character: '\u2029' }
    ];

    function overlappingAroundLineBreak(lineBreak: string): JsonObject {
        const outer = `s3://example-lake/la${lineBreak}ke/`;

        return twoTablesAt(outer, `${outer}inventory/`);
    }

    it.each(lineBreakCharacters)('accepts a prefix with $name inside a folder name', ({ character }) => {
        const document = singleTableAt(`s3://example-lake/la${character}ke/`);

        expectAccepted(document);
    });

    it.each(lineBreakCharacters)('anchors the overlap at the later table for $name', ({ character }) => {
        const document = overlappingAroundLineBreak(character);

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(LATER_LOCATION_POINTER, 'overlaps', LOCATION_POINTER)]);
    });

    it.each(lineBreakCharacters)('keeps the overlap message on one line for $name', ({ character }) => {
        const document = overlappingAroundLineBreak(character);

        const errors = errorsOf(document);

        expect(errors).toHaveLength(1);
        expect(lineBreaksIn(errors[0])).toEqual([]);
    });
});
