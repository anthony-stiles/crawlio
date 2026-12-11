import { ConfigDocument, JsonObject, JsonValue, documentWith } from './support/ConfigDocument';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { verifyAcceptances, verifyRejections } from './support/CaseVerification';
import { columnsNamed } from './support/TableDocuments';
import { errorAt, errorsOf, expectAccepted, expectErrorAt } from './support/ValidationExpectations';

interface NamedCharacter {
    readonly name: string;
    readonly character: string;
}

const DELIMITER_POINTER = '/tables/1/format/delimiter';
const QUOTE_CHAR_POINTER = '/tables/1/format/quoteChar';
const EMOJI = '\u{1F600}';
const LETTER_WITH_COMBINING_ACCENT = 'e\u0301';

function csvFormatWith(settings: JsonObject): JsonObject {
    return { type: 'csv', ...settings };
}

function csvTableFormatted(format: JsonObject): JsonObject {
    return documentWith('/tables/1/format', format);
}

function delimitedBy(delimiter: JsonValue): JsonObject {
    return csvTableFormatted(csvFormatWith({ delimiter }));
}

function quotedWith(quoteChar: JsonValue, settings: JsonObject = {}): JsonObject {
    return csvTableFormatted(csvFormatWith({ ...settings, quoteChar }));
}

function documentWithCsvAtThirdTable(format: JsonObject): JsonObject {
    return ConfigDocument.valid()
        .set('/tables/2/format', format)
        .set('/tables/2/columns', columnsNamed('item_id'))
        .build();
}

describe('csv delimiter', () => {
    const rejections: Rejection[] = [
        rejection('a line feed', delimitedBy('\n'), DELIMITER_POINTER),
        rejection('a carriage return', delimitedBy('\r'), DELIMITER_POINTER),
        rejection('a letter followed by a combining accent', delimitedBy(LETTER_WITH_COMBINING_ACCENT), DELIMITER_POINTER)
    ];

    const acceptances: Acceptance[] = [
        acceptance('a semicolon', delimitedBy(';')),
        acceptance('a single emoji that takes two UTF-16 units', delimitedBy(EMOJI))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('csv quote character', () => {
    const rejections: Rejection[] = [
        rejection('a line feed', quotedWith('\n'), QUOTE_CHAR_POINTER),
        rejection('a carriage return', quotedWith('\r'), QUOTE_CHAR_POINTER),
        rejection('a letter followed by a combining accent', quotedWith(LETTER_WITH_COMBINING_ACCENT), QUOTE_CHAR_POINTER),
        rejection('a comma while the delimiter is omitted', quotedWith(','), QUOTE_CHAR_POINTER),
        rejection('a comma equal to the explicit delimiter', quotedWith(',', { delimiter: ',' }), QUOTE_CHAR_POINTER),
        rejection('a pipe equal to the delimiter', quotedWith('|', { delimiter: '|' }), QUOTE_CHAR_POINTER),
        rejection('a tab equal to the delimiter', quotedWith('\t', { delimiter: '\t' }), QUOTE_CHAR_POINTER),
        rejection(
            'a quote character equal to the delimiter in a later table',
            documentWithCsvAtThirdTable(csvFormatWith({ delimiter: '|', quoteChar: '|' })),
            '/tables/2/format/quoteChar'
        )
    ];

    const acceptances: Acceptance[] = [
        acceptance('a double quote while the delimiter is omitted', quotedWith('"')),
        acceptance('no quote character while the delimiter is omitted', quotedWith(null)),
        acceptance('no quote character with a pipe delimiter', quotedWith(null, { delimiter: '|' })),
        acceptance('a comma with a pipe delimiter', quotedWith(',', { delimiter: '|' })),
        acceptance('a pipe with a tab delimiter', quotedWith('|', { delimiter: '\t' })),
        acceptance('a single emoji that takes two UTF-16 units', quotedWith(EMOJI))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('csv delimiter and quote character shape', () => {
    const rejections: Rejection[] = [
        rejection('an empty delimiter', delimitedBy(''), DELIMITER_POINTER),
        rejection('an empty quote character', quotedWith(''), QUOTE_CHAR_POINTER),
        rejection('a carriage return and a line feed as the delimiter', delimitedBy('\r\n'), DELIMITER_POINTER),
        rejection('two letters as the delimiter', delimitedBy('ab'), DELIMITER_POINTER),
        rejection('two letters as the quote character', quotedWith('ab'), QUOTE_CHAR_POINTER),
        rejection('two emojis as the delimiter', delimitedBy(`${EMOJI}${EMOJI}`), DELIMITER_POINTER),
        rejection('two emojis as the quote character', quotedWith(`${EMOJI}${EMOJI}`), QUOTE_CHAR_POINTER),
        rejection('two lone high surrogates as the delimiter', delimitedBy('\ud83d\ud83d'), DELIMITER_POINTER),
        rejection('a reversed surrogate pair as the quote character', quotedWith('\ude00\ud83d'), QUOTE_CHAR_POINTER),
        rejection('a number as the delimiter', delimitedBy(5), DELIMITER_POINTER),
        rejection('a number as the quote character', quotedWith(5), QUOTE_CHAR_POINTER),
        rejection('false as the quote character', quotedWith(false), QUOTE_CHAR_POINTER),
        rejection('null as the delimiter', delimitedBy(null), DELIMITER_POINTER)
    ];

    const acceptances: Acceptance[] = [
        acceptance('a form feed as the delimiter', delimitedBy('\f')),
        acceptance('a vertical tab as the delimiter', delimitedBy('\v')),
        acceptance('a file separator as the delimiter', delimitedBy('\u001c')),
        acceptance('a next line character as the delimiter', delimitedBy('\u0085')),
        acceptance('a line separator as the delimiter', delimitedBy('\u2028')),
        acceptance('a paragraph separator as the delimiter', delimitedBy('\u2029')),
        acceptance('a null character as the delimiter', delimitedBy('\u0000')),
        acceptance('a lone high surrogate as the delimiter', delimitedBy('\ud800')),
        acceptance('a line separator as the quote character', quotedWith('\u2028')),
        acceptance('a next line character as the quote character', quotedWith('\u0085')),
        acceptance('a form feed as the quote character', quotedWith('\f')),
        acceptance('a lone high surrogate as the quote character', quotedWith('\ud800'))
    ];

    verifyRejections(rejections);
    verifyAcceptances(acceptances);
});

describe('csv quote character against the delimiter in every spelling', () => {
    const clashingCharacters: NamedCharacter[] = [
        { name: 'a semicolon', character: ';' },
        { name: 'a double quote', character: '"' },
        { name: 'a space', character: ' ' },
        { name: 'a null character', character: '\u0000' },
        { name: 'a line separator', character: '\u2028' },
        { name: 'a next line character', character: '\u0085' },
        { name: 'an emoji that takes two UTF-16 units', character: EMOJI },
        { name: 'a lone high surrogate', character: '\ud800' }
    ];

    const acceptances: Acceptance[] = [
        acceptance('two different emojis', quotedWith('\u{1F601}', { delimiter: EMOJI })),
        acceptance('an emoji delimiter with a comma quote character', quotedWith(',', { delimiter: EMOJI })),
        acceptance('a comma delimiter with an emoji quote character', quotedWith(EMOJI, { delimiter: ',' })),
        acceptance('two different line break like characters', quotedWith('\u0085', { delimiter: '\u2028' })),
        acceptance('two different lone surrogates', quotedWith('\ud801', { delimiter: '\ud800' })),
        acceptance('no quote character with a tab delimiter', quotedWith(null, { delimiter: '\t' })),
        acceptance('no quote character with an emoji delimiter', quotedWith(null, { delimiter: EMOJI })),
        acceptance('no quote character with a double quote delimiter', quotedWith(null, { delimiter: '"' })),
        acceptance('no quote character with a lone surrogate delimiter', quotedWith(null, { delimiter: '\ud800' })),
        acceptance('a semicolon quote character while the delimiter is omitted', quotedWith(';')),
        acceptance('a tab quote character while the delimiter is omitted', quotedWith('\t')),
        acceptance('a double quote delimiter with the default quote character omitted', delimitedBy('"'))
    ];

    it.each(clashingCharacters)('rejects $name as both the delimiter and the quote character', ({ character }) => {
        const document = quotedWith(character, { delimiter: character });

        expectErrorAt(document, QUOTE_CHAR_POINTER, 'delimiter');
    });

    verifyAcceptances(acceptances);
});

describe('csv rules in documents with other table formats', () => {
    it('reports only the csv table that clashes', () => {
        const document = csvTableFormatted(csvFormatWith({ delimiter: ';', quoteChar: ';' }));

        const errors = errorsOf(document);

        expect(errors).toEqual([errorAt(QUOTE_CHAR_POINTER, 'delimiter')]);
    });

    it('reports every csv table that clashes in table order', () => {
        const document = ConfigDocument.valid()
            .set('/tables/1/format', csvFormatWith({ delimiter: ';', quoteChar: ';' }))
            .set('/tables/2/format', csvFormatWith({ delimiter: '|', quoteChar: '|' }))
            .set('/tables/2/columns', columnsNamed('item_id'))
            .build();

        const errors = errorsOf(document);

        expect(errors).toEqual([
            errorAt(QUOTE_CHAR_POINTER, 'delimiter'),
            errorAt('/tables/2/format/quoteChar', 'delimiter')
        ]);
    });

    it('accepts a csv table that keeps the defaults next to a csv table with its own settings', () => {
        const document = ConfigDocument.valid()
            .set('/tables/2/format', csvFormatWith({ delimiter: '|', quoteChar: ',' }))
            .set('/tables/2/columns', columnsNamed('item_id'))
            .build();

        expectAccepted(document);
    });
});
