import schema from '../schema/crawlio-config.schema.json';
import { documentWith } from './support/ConfigDocument';
import { patternsIn, shorthandEscapesIn } from './support/SchemaPatterns';
import { expectErrorAt } from './support/ValidationExpectations';

const SCHEMA_PATTERNS = patternsIn(schema);

const CYRILLIC_SMALL_A = '\u0430';
const FULLWIDTH_DIGIT_ONE = '\uff11';

describe('schema patterns', () => {
    it('include the deployment and the glue name patterns of the contract', () => {
        expect(SCHEMA_PATTERNS).toEqual(expect.arrayContaining(['^[a-z0-9][a-z0-9-]{1,62}$', '^[a-z0-9_]{1,255}$']));
    });

    it.each(SCHEMA_PATTERNS)('%s uses no shorthand class or boundary escape', (pattern) => {
        expect(shorthandEscapesIn(pattern)).toEqual([]);
    });
});

describe('the pattern audit', () => {
    it('collects patterns from definitions, nested schemas and pattern properties only', () => {
        const auditedSchema = {
            properties: { pattern: { type: 'string' }},
            patternProperties: { '^x-': { pattern: '^nested$' }},
            $defs: { Named: { pattern: '^named$' }}
        };

        expect(patternsIn(auditedSchema).sort()).toEqual(['^named$', '^nested$', '^x-']);
    });

    it.each(['\\d{4}', '^\\w+$', '[\\s,]', '\\bword', '\\D', '\\W', '\\S', '\\B'])('finds the shorthand escape in %s', (pattern) => {
        expect(shorthandEscapesIn(pattern)).toHaveLength(1);
    });

    it.each(['\\\\d', '^\\{value\\}$', '[0-9]{4}', '\\/', '\\.'])('finds no shorthand escape in %s', (pattern) => {
        expect(shorthandEscapesIn(pattern)).toEqual([]);
    });
});

describe('ASCII-only identifier patterns', () => {
    it('reject a deployment containing a Cyrillic letter that looks Latin', () => {
        const document = documentWith('/deployment', `ex${CYRILLIC_SMALL_A}mple-prod`);

        expectErrorAt(document, '/deployment');
    });

    it('reject a table name containing a fullwidth digit', () => {
        const document = documentWith('/tables/0/name', `table${FULLWIDTH_DIGIT_ONE}`);

        expectErrorAt(document, '/tables/0/name');
    });
});
