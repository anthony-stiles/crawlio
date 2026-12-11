import { ConfigDocument, JsonObject, documentWith } from './support/ConfigDocument';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { verifyAcceptances, verifyRejections } from './support/CaseVerification';
import { columnsNamed, partitionKeysNamed } from './support/TableDocuments';
import { errorAt, errorsOf } from './support/ValidationExpectations';

interface PartitionedTable {
    readonly defaultKeys: readonly string[];
    readonly tableKeys?: readonly string[];
    readonly columns: readonly string[];
}

interface NamedText {
    readonly description: string;
    readonly text: string;
}

interface NamePair {
    readonly description: string;
    readonly first: string;
    readonly second: string;
}

const CSV_TABLE_COLUMNS = '/tables/1/columns';
const FIRST_COLUMN_NAME = `${CSV_TABLE_COLUMNS}/0/name`;
const SECOND_COLUMN_NAME = `${CSV_TABLE_COLUMNS}/1/name`;
const FOURTH_COLUMN_NAME = `${CSV_TABLE_COLUMNS}/3/name`;
const PARQUET_TABLE_COLUMNS = '/tables/0/columns';
const FIRST_PARQUET_COLUMN_NAME = `${PARQUET_TABLE_COLUMNS}/0/name`;
const SECOND_PARQUET_COLUMN_NAME = `${PARQUET_TABLE_COLUMNS}/1/name`;

function parquetTableWithColumns(...names: string[]): JsonObject {
    return documentWith(PARQUET_TABLE_COLUMNS, columnsNamed(...names));
}

function csvTableWithColumns(...names: string[]): JsonObject {
    return documentWith(CSV_TABLE_COLUMNS, columnsNamed(...names));
}

function jsonTableWithColumns(...names: string[]): JsonObject {
    return documentWith('/tables/2/columns', columnsNamed(...names));
}

function csvTableNamedColumn(name: string): JsonObject {
    return documentWith(CSV_TABLE_COLUMNS, [{ name, type: 'string' }]);
}

function partitionedCsvTable({ defaultKeys, tableKeys, columns }: PartitionedTable): JsonObject {
    const document = ConfigDocument.valid()
        .set('/defaults/partitionKeys', partitionKeysNamed(...defaultKeys))
        .set(CSV_TABLE_COLUMNS, columnsNamed(...columns));
    if (tableKeys) {
        document.set('/tables/1/partitionKeys', partitionKeysNamed(...tableKeys));
    }

    return document.build();
}

function documentWithTablesSharingColumns(first: string, second: string): JsonObject {
    return ConfigDocument.valid()
        .set(CSV_TABLE_COLUMNS, columnsNamed(first, 'amount'))
        .set('/tables/2/columns', columnsNamed(second, 'amount'))
        .build();
}

function collidingNames(description: string, first: string, second: string): Rejection {
    return rejection(description, csvTableWithColumns(first, second), SECOND_COLUMN_NAME, 'duplicate column', FIRST_COLUMN_NAME);
}

describe('column list', () => {
    const rejections: Rejection[] = [
        rejection('an empty column list on a json table', documentWith('/tables/2/columns', []), '/tables/2/columns')
    ];

    verifyRejections(rejections);
});

describe('column name that is blank', () => {
    const rejections: Rejection[] = [
        rejection('a single space', csvTableNamedColumn(' '), FIRST_COLUMN_NAME),
        rejection('a tab and a line feed', csvTableNamedColumn('\t\n'), FIRST_COLUMN_NAME),
        rejection('a non-breaking space', csvTableNamedColumn('\u00a0'), FIRST_COLUMN_NAME),
        rejection('a blank name after a named column', csvTableWithColumns('policy_id', ' '), SECOND_COLUMN_NAME),
        rejection('a blank name in a later json table', jsonTableWithColumns('policy_id', ' '), '/tables/2/columns/1/name')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a name with surrounding spaces', csvTableNamedColumn(' id '))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('column name uniqueness', () => {
    const rejections: Rejection[] = [
        rejection('the same name twice', csvTableWithColumns('policy_id', 'policy_id'), SECOND_COLUMN_NAME, 'policy_id', '0'),
        rejection('names that differ only in case', csvTableWithColumns('Policy_Id', 'policy_id'), SECOND_COLUMN_NAME, 'policy_id', '0'),
        rejection(
            'a repeat after other columns',
            csvTableWithColumns('order_id', 'amount', 'Policy_Id', 'policy_id'),
            FOURTH_COLUMN_NAME,
            'policy_id',
            '2'
        ),
        rejection('non-ASCII names that differ only in case', csvTableWithColumns('Ärger', 'ärger'), SECOND_COLUMN_NAME, 'ärger', '0'),
        rejection('a repeat in a later json table', jsonTableWithColumns('policy_id', 'POLICY_ID'), '/tables/2/columns/1/name', 'POLICY_ID', '0')
    ];

    const acceptances: Acceptance[] = [
        acceptance('different names', csvTableWithColumns('policy_id', 'policy_key')),
        acceptance('the same names in different tables', documentWithTablesSharingColumns('policy_id', 'policy_id')),
        acceptance('names differing only in case in different tables', documentWithTablesSharingColumns('Policy_Id', 'policy_id'))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);

    it('reports every later spelling of a name once', () => {
        const document = csvTableWithColumns('policy_id', 'Policy_Id', 'POLICY_ID');

        const errors = errorsOf(document);

        expect(errors).toHaveLength(2);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(SECOND_COLUMN_NAME, 'Policy_Id'),
            errorAt(`${CSV_TABLE_COLUMNS}/2/name`, 'POLICY_ID')
        ]));
    });
});

describe('column names and partition keys', () => {
    const rejections: Rejection[] = [
        rejection(
            'a column named like a default key in another case',
            partitionedCsvTable({ defaultKeys: ['dt'], columns: ['comp_cd', 'DT']}),
            SECOND_COLUMN_NAME,
            'DT'
        ),
        rejection(
            'a column named exactly like a default key',
            partitionedCsvTable({ defaultKeys: ['dt'], columns: ['dt']}),
            FIRST_COLUMN_NAME,
            'dt'
        ),
        rejection(
            'a column named like one of several default keys',
            partitionedCsvTable({ defaultKeys: ['year', 'month', 'day'], columns: ['amount', 'Day']}),
            SECOND_COLUMN_NAME,
            'Day'
        ),
        rejection(
            'a column named like a key of the table',
            partitionedCsvTable({ defaultKeys: ['dt'], tableKeys: ['region'], columns: ['Region']}),
            FIRST_COLUMN_NAME,
            'Region'
        ),
        rejection(
            'a column of a later json table named like a default key',
            ConfigDocument.valid()
                .set('/defaults/partitionKeys', partitionKeysNamed('dt'))
                .set('/tables/2/columns', columnsNamed('DT'))
                .build(),
            '/tables/2/columns/0/name',
            'DT'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance('a table without keys that overrides the default keys', partitionedCsvTable({ defaultKeys: ['dt'], tableKeys: [], columns: ['DT']})),
        acceptance('a table whose own keys replace the default keys', partitionedCsvTable({ defaultKeys: ['dt'], tableKeys: ['region'], columns: ['DT']})),
        acceptance('columns named like a key in no scope', partitionedCsvTable({ defaultKeys: [], columns: ['dt']})),
        acceptance('columns that only contain a key name', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['dt_utc', 'edt']}))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('column names made only of whitespace', () => {
    const blankNames: NamedText[] = [
        { description: 'an empty name', text: '' },
        { description: 'an ideographic space', text: '\u3000' },
        { description: 'a next line character', text: '\u0085' },
        { description: 'a file separator', text: '\u001c' },
        { description: 'a unit separator', text: '\u001f' },
        { description: 'a vertical tab and a form feed', text: '\u000b\u000c' },
        { description: 'a line separator', text: '\u2028' },
        { description: 'a paragraph separator', text: '\u2029' },
        { description: 'an ogham space mark', text: '\u1680' },
        { description: 'an em quad', text: '\u2003' },
        { description: 'a narrow no-break space', text: '\u202f' },
        { description: 'a medium mathematical space', text: '\u205f' },
        { description: 'every kind of whitespace mixed', text: ' \u00a0\t\u3000\n\u2000\u200a\u0085' }
    ];

    const acceptances: NamedText[] = [
        { description: 'a zero width space', text: '\u200b' },
        { description: 'a byte order mark', text: '\ufeff' },
        { description: 'a Mongolian vowel separator', text: '\u180e' },
        { description: 'a null character', text: '\u0000' },
        { description: 'a zero width space between spaces', text: ' \u200b ' }
    ];

    verifyRejections(blankNames.map(({ description, text }) => rejection(description, csvTableNamedColumn(text), FIRST_COLUMN_NAME)));
    verifyAcceptances(acceptances.map(({ description, text }) => acceptance(`${description} as the only character`, csvTableNamedColumn(text))));
});

describe('column names that collide once whitespace is stripped', () => {
    const collisions: NamePair[] = [
        { description: 'a leading space against an uppercase name', first: ' id', second: 'ID' },
        { description: 'a trailing line feed against an uppercase name', first: 'id\n', second: 'ID' },
        { description: 'non-breaking and ideographic space padding', first: '\u00a0id', second: 'id\u3000' },
        { description: 'Unicode padding against ASCII padding', first: '\u3000ID\u2003', second: ' id\t' },
        { description: 'a file separator in front', first: '\u001cid', second: 'id' },
        { description: 'a next line character in front', first: '\u0085id', second: 'id' },
        { description: 'a line separator behind', first: 'Id\u2028', second: 'id' },
        { description: 'vertical tab and form feed padding', first: '\u000bID\u000c', second: 'id' },
        { description: 'padding on the later name', first: 'id', second: ' id ' },
        { description: 'padding around a name with an inner space', first: 'a b', second: ' A B\t' },
        { description: 'padding on a later non-ASCII name', first: 'ärger', second: '\u00a0ÄRGER' }
    ];

    const distinctNames: NamePair[] = [
        { description: 'a zero width space in front', first: 'id', second: '\u200bid' },
        { description: 'a byte order mark behind', first: 'id', second: 'id\ufeff' },
        { description: 'a byte order mark in front', first: 'id', second: '\ufeffid' },
        { description: 'a Mongolian vowel separator behind', first: 'id', second: 'id\u180e' },
        { description: 'a null character behind', first: 'id', second: 'id\u0000' },
        { description: 'different invisible characters at opposite ends', first: '\u200bid', second: 'id\ufeff' },
        { description: 'an inner space against none', first: 'a b', second: 'ab' },
        { description: 'one inner space against two', first: 'a b', second: 'a  b' },
        { description: 'an inner space against an inner tab', first: 'a b', second: 'a\tb' }
    ];

    verifyRejections(collisions.map(({ description, first, second }) => collidingNames(description, first, second)));
    verifyAcceptances(distinctNames.map(({ description, first, second }) => acceptance(description, csvTableWithColumns(first, second))));

    it('names the first spelling for every later copy', () => {
        const document = csvTableWithColumns('id', ' ID', 'Id\t');

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(`${CSV_TABLE_COLUMNS}/1/name`, FIRST_COLUMN_NAME),
            errorAt(`${CSV_TABLE_COLUMNS}/2/name`, FIRST_COLUMN_NAME)
        ]);
    });

    it('names the matching earlier column for each of several repeats', () => {
        const document = csvTableWithColumns('a', 'b', 'A', ' B', 'a');

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(`${CSV_TABLE_COLUMNS}/2/name`, FIRST_COLUMN_NAME),
            errorAt(`${CSV_TABLE_COLUMNS}/3/name`, SECOND_COLUMN_NAME),
            errorAt(`${CSV_TABLE_COLUMNS}/4/name`, FIRST_COLUMN_NAME)
        ]);
    });
});

describe('column names that fold to the same lowercase text', () => {
    const collisions: NamePair[] = [
        { description: 'an uppercase word with an umlaut', first: 'ÄRGER', second: 'ärger' },
        { description: 'a Greek word ending in a final sigma', first: 'ΣΑΣ', second: 'σας' },
        { description: 'a lone capital sigma', first: 'Σ', second: 'σ' },
        { description: 'the Kelvin sign', first: '\u212a', second: 'k' },
        { description: 'a dotted capital I', first: 'İ', second: 'i\u0307' },
        { description: 'an accented capital letter', first: 'É', second: 'é' }
    ];

    const distinctNames: NamePair[] = [
        { description: 'a sharp s against two s', first: 'ß', second: 'ss' },
        { description: 'a Greek word with a medial sigma at the end', first: 'ΣΑΣ', second: 'σασ' },
        { description: 'a precomposed accent against a combining accent', first: 'é', second: 'e\u0301' },
        { description: 'a dotless i against an uppercase I', first: 'ı', second: 'I' },
        { description: 'a long s against s', first: 'ſ', second: 's' },
        { description: 'a dotted capital I against i', first: 'İ', second: 'i' },
        { description: 'an uppercase word against a sharp s spelling', first: 'STRASSE', second: 'Straße' }
    ];

    verifyRejections(collisions.map(({ description, first, second }) => collidingNames(description, first, second)));
    verifyAcceptances(distinctNames.map(({ description, first, second }) => acceptance(description, csvTableWithColumns(first, second))));
});

describe('column names and partition keys once whitespace is stripped', () => {
    const rejections: Rejection[] = [
        rejection('a padded uppercase column', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['comp_cd', ' DT\t']}), SECOND_COLUMN_NAME, 'partition key'),
        rejection('a column padded with a file separator', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['\u001cdt']}), FIRST_COLUMN_NAME, 'partition key'),
        rejection('a column padded with Unicode spaces', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['\u3000dt\u00a0']}), FIRST_COLUMN_NAME, 'partition key'),
        rejection('the Kelvin sign against the key k', partitionedCsvTable({ defaultKeys: ['k'], columns: ['\u212a']}), FIRST_COLUMN_NAME, 'partition key'),
        rejection('a padded column against a key of the table', partitionedCsvTable({ defaultKeys: [], tableKeys: ['region'], columns: [' REGION ']}), FIRST_COLUMN_NAME, 'partition key')
    ];

    const acceptances: Acceptance[] = [
        acceptance('a zero width space in front of the key name', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['\u200bdt']})),
        acceptance('a byte order mark behind the key name', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['dt\ufeff']})),
        acceptance('a key name split by a space', partitionedCsvTable({ defaultKeys: ['dt'], columns: ['d t']})),
        acceptance('a long s against the key s', partitionedCsvTable({ defaultKeys: ['s'], columns: ['ſ']})),
        acceptance('a dotted capital I against the key i', partitionedCsvTable({ defaultKeys: ['i'], columns: ['İ']})),
        acceptance('a sharp s against the key ss', partitionedCsvTable({ defaultKeys: ['ss'], columns: ['ß']}))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('column names with whitespace inside or around them', () => {
    const acceptances: Acceptance[] = [
        acceptance('a name with inner spaces', csvTableWithColumns('policy id')),
        acceptance('a name with surrounding tabs', csvTableWithColumns('\tpolicy_id\t')),
        acceptance('a name with a trailing non-breaking space', csvTableWithColumns('policy_id\u00a0')),
        acceptance('the same name with padding in another table', documentWithTablesSharingColumns('policy_id', ' policy_id '))
    ];

    verifyAcceptances(acceptances);
});

describe('column name collisions across tables and partition key scopes', () => {
    it('reports a colliding column of every table that inherits the default keys', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/partitionKeys', partitionKeysNamed('dt'))
            .set(CSV_TABLE_COLUMNS, columnsNamed('DT'))
            .set('/tables/2/columns', columnsNamed('Dt'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(FIRST_COLUMN_NAME, 'DT'),
            errorAt('/tables/2/columns/0/name', 'Dt')
        ]);
    });

    it('reports only the table that inherits the default keys when another table has none', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/partitionKeys', partitionKeysNamed('dt'))
            .set('/tables/1/partitionKeys', [])
            .set(CSV_TABLE_COLUMNS, columnsNamed('DT'))
            .set('/tables/2/columns', columnsNamed('DT'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt('/tables/2/columns/0/name', 'DT')]);
    });

    it('checks each table against its own keys only', () => {
        const document = ConfigDocument.valid()
            .set('/defaults/partitionKeys', partitionKeysNamed('dt'))
            .set('/tables/1/partitionKeys', partitionKeysNamed('region'))
            .set(CSV_TABLE_COLUMNS, columnsNamed('DT', 'Region'))
            .set('/tables/2/columns', columnsNamed('DT', 'Region'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(SECOND_COLUMN_NAME, 'Region'),
            errorAt('/tables/2/columns/0/name', 'DT')
        ]);
    });

    it('reports a repeated column that also has the name of a key under every rule that applies', () => {
        const document = partitionedCsvTable({ defaultKeys: ['dt'], columns: ['dt', 'DT']});

        const errors = errorsOf(document);

        expect(errors).toHaveLength(3);
        expect(errors).toEqual(expect.arrayContaining([
            errorAt(SECOND_COLUMN_NAME, 'duplicate', FIRST_COLUMN_NAME),
            errorAt(FIRST_COLUMN_NAME, 'partition key'),
            errorAt(SECOND_COLUMN_NAME, 'partition key')
        ]));
    });

    it('reports a repeated column in each table that has one', () => {
        const document = ConfigDocument.valid()
            .set(CSV_TABLE_COLUMNS, columnsNamed('a', 'A'))
            .set('/tables/2/columns', columnsNamed('b', 'c', 'C'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(SECOND_COLUMN_NAME, 'duplicate', FIRST_COLUMN_NAME),
            errorAt('/tables/2/columns/2/name', 'duplicate', '/tables/2/columns/1/name')
        ]);
    });
});

describe('column names of a parquet table', () => {
    const rejections: Rejection[] = [
        rejection('a repeated name', parquetTableWithColumns('policy_id', 'policy_id'), SECOND_PARQUET_COLUMN_NAME, 'policy_id', FIRST_PARQUET_COLUMN_NAME),
        rejection('names that differ in case and padding', parquetTableWithColumns(' id', 'ID'), SECOND_PARQUET_COLUMN_NAME, 'duplicate column', FIRST_PARQUET_COLUMN_NAME),
        rejection('a blank name', parquetTableWithColumns('policy_id', '\u00a0'), SECOND_PARQUET_COLUMN_NAME),
        rejection(
            'a name like a default key',
            ConfigDocument.valid()
                .set('/defaults/partitionKeys', partitionKeysNamed('dt'))
                .set(PARQUET_TABLE_COLUMNS, columnsNamed('DT'))
                .build(),
            FIRST_PARQUET_COLUMN_NAME,
            'partition key'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance('distinct names', parquetTableWithColumns('policy_id', 'policy_key'))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});
