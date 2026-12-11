import { GLUE_DENIED_ACTIONS, GLUE_READ_ACTIONS, GLUE_UNCALLED_ACTIONS, GLUE_WRITE_ACTIONS } from './support/CrawlioContract';
import { createFixture, CrawlioFixture } from './support/CrawlioFixture';
import {
    APPLY_PARTITION_HANDLER,
    INGEST_HANDLER,
    LIST_TABLES_HANDLER,
    PLAN_TABLE_HANDLER,
    SUMMARIZE_RUN_HANDLER
} from './support/CrawlioFunctions';
import { GlueAllowances } from './support/GlueAllowances';
import { GLUE_CATALOG_ARN, glueDatabaseArn, glueTableArn } from './support/GlueArns';
import { sortedUnique } from './support/TemplateJson';

interface GlueFunction {
    readonly name: string;
    readonly handler: string;
    readonly actions: readonly string[];
}

const LISTED_DATABASE = 'example_shared';
const LISTED_TABLE = 'inventory';
const EXCLUSIVE_DATABASE = 'example_owned';
const UNLISTED_TABLES = ['unowned', 'inventory_archive', 'inventory2', 'invento', 'rates'];
const GET_TABLES = 'glue:GetTables';
const EXPECTED_SCOPE = sortedUnique([
    GLUE_CATALOG_ARN,
    glueDatabaseArn(LISTED_DATABASE),
    glueTableArn(LISTED_DATABASE, LISTED_TABLE),
    glueDatabaseArn(EXCLUSIVE_DATABASE),
    glueTableArn(EXCLUSIVE_DATABASE, '*')
]);

const WRITING_FUNCTIONS: readonly GlueFunction[] = [
    { name: 'ingest', handler: INGEST_HANDLER, actions: [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS]},
    { name: 'apply_partition', handler: APPLY_PARTITION_HANDLER, actions: [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS]}
];
const READING_FUNCTIONS: readonly GlueFunction[] = [{ name: 'plan_table', handler: PLAN_TABLE_HANDLER, actions: GLUE_READ_ACTIONS }];
const GLUE_FUNCTIONS = [...WRITING_FUNCTIONS, ...READING_FUNCTIONS];
const FUNCTIONS_WITHOUT_GLUE_ACCESS = [
    { name: 'list_tables', handler: LIST_TABLES_HANDLER },
    { name: 'summarize_run', handler: SUMMARIZE_RUN_HANDLER }
];
const EVERY_FUNCTION = [...GLUE_FUNCTIONS, ...FUNCTIONS_WITHOUT_GLUE_ACCESS];

function scopedFixture(): CrawlioFixture {
    return createFixture({
        catalog: {
            databases: [
                { name: LISTED_DATABASE, tables: [LISTED_TABLE]},
                { name: EXCLUSIVE_DATABASE, exclusive: true }
            ]
        }
    });
}

function onlyWriteActions(actions: readonly string[]): string[] {
    return actions.filter((action) => GLUE_WRITE_ACTIONS.includes(action));
}

const EVERY_GLUE_READ_ACTION = [...GLUE_READ_ACTIONS, ...GLUE_UNCALLED_ACTIONS];

function onlyReadActions(actions: readonly string[]): string[] {
    return actions.filter((action) => EVERY_GLUE_READ_ACTION.includes(action));
}

describe('Glue table scope', () => {
    let fixture: CrawlioFixture;
    let templateAllowances: GlueAllowances;

    beforeAll(() => {
        fixture = scopedFixture();
        templateAllowances = GlueAllowances.inTemplate(fixture.resources);
    });

    describe.each(GLUE_FUNCTIONS)('the $name function', ({ handler, actions }) => {
        it('allows each Glue action on exactly the catalog, the databases, the listed tables and the tables of the exclusive database', () => {
            const { resourcesByAction } = fixture.resources.permissionsOfFunction(handler).allowed;

            const tableActions = actions.filter((action) => action !== GET_TABLES);

            expect(Object.fromEntries(tableActions.map((action) => [action, resourcesByAction[action]]))).toEqual(
                Object.fromEntries(tableActions.map((action) => [action, EXPECTED_SCOPE]))
            );
        });

        it('scopes glue:GetTables like every other Glue action', () => {
            const { resourcesByAction } = fixture.resources.permissionsOfFunction(handler).allowed;

            expect(resourcesByAction[GET_TABLES]).toEqual(EXPECTED_SCOPE);
        });

        it('allows no Glue action on any table of a listed database that is not listed', () => {
            const allowances = GlueAllowances.ofRole(fixture.resources.permissionsOfFunction(handler));

            const allowedOnUnlisted = UNLISTED_TABLES.filter((table) => allowances.isAllowedOn(glueTableArn(LISTED_DATABASE, table)));

            expect(allowedOnUnlisted).toEqual([]);
        });
    });

    describe.each(WRITING_FUNCTIONS)('the $name function writing tables', ({ handler }) => {
        it('can write the listed table', () => {
            const allowances = GlueAllowances.ofRole(fixture.resources.permissionsOfFunction(handler));

            expect(onlyWriteActions(allowances.actionsAllowedOn(glueTableArn(LISTED_DATABASE, LISTED_TABLE)))).toEqual(sortedUnique(GLUE_WRITE_ACTIONS));
        });

        it('can write any table of the exclusive database', () => {
            const allowances = GlueAllowances.ofRole(fixture.resources.permissionsOfFunction(handler));

            expect(onlyWriteActions(allowances.actionsAllowedOn(glueTableArn(EXCLUSIVE_DATABASE, 'any_table')))).toEqual(sortedUnique(GLUE_WRITE_ACTIONS));
        });
    });

    describe.each(READING_FUNCTIONS)('the $name function reading tables', ({ handler }) => {
        it('can read the listed table and cannot write it', () => {
            const allowances = GlueAllowances.ofRole(fixture.resources.permissionsOfFunction(handler));

            const actionsOnTable = allowances.actionsAllowedOn(glueTableArn(LISTED_DATABASE, LISTED_TABLE));

            expect(onlyReadActions(actionsOnTable)).toEqual(sortedUnique(GLUE_READ_ACTIONS));
            expect(onlyWriteActions(actionsOnTable)).toEqual([]);
        });
    });

    describe('a table of a listed database that is not listed', () => {
        it.each(UNLISTED_TABLES)('is writable by no Allow anywhere in the template: %s', (table) => {
            const actions = templateAllowances.actionsAllowedOn(glueTableArn(LISTED_DATABASE, table));

            expect(onlyWriteActions(actions)).toEqual([]);
        });

        it.each(UNLISTED_TABLES)('is readable by no Allow anywhere in the template, including GetTables: %s', (table) => {
            const actions = templateAllowances.actionsAllowedOn(glueTableArn(LISTED_DATABASE, table));

            expect(onlyReadActions(actions)).toEqual([]);
        });

        it.each(UNLISTED_TABLES)('is matched by no Glue Allow of any action: %s', (table) => {
            expect(templateAllowances.actionsAllowedOn(glueTableArn(LISTED_DATABASE, table))).toEqual([]);
        });
    });

    describe('Glue resources outside the catalog configuration', () => {
        it.each([
            ['a database that is not configured', glueDatabaseArn('example_other')],
            ['a database named like the start of a configured one', glueDatabaseArn('example')],
            ['a database named like a configured one with a longer name', glueDatabaseArn(`${LISTED_DATABASE}_shadow`)],
            ['the listed table name in a database that is not configured', glueTableArn('example_other', LISTED_TABLE)],
            ['the listed table name in a database named like a configured one', glueTableArn(`${LISTED_DATABASE}_shadow`, LISTED_TABLE)]
        ])('is not allowed for %s', (_label, arn) => {
            expect(templateAllowances.actionsAllowedOn(arn)).toEqual([]);
        });
    });

    describe('wildcards', () => {
        it('allows Glue actions on a wildcard only for the tables of the exclusive database', () => {
            expect(templateAllowances.wildcardResources).toEqual([glueTableArn(EXCLUSIVE_DATABASE, '*')]);
        });

        it('allows no table wildcard for the listed database', () => {
            expect(templateAllowances.wildcardResources).not.toContain(glueTableArn(LISTED_DATABASE, '*'));
        });

        it('allows every table of the exclusive database', () => {
            expect(templateAllowances.isAllowedOn(glueTableArn(EXCLUSIVE_DATABASE, 'created_later'))).toBe(true);
        });
    });

    describe('the same table name in two databases', () => {
        it('allows each table by its own exact ARN', () => {
            const tables = createFixture({
                catalog: {
                    databases: [
                        { name: 'example_first', tables: [LISTED_TABLE]},
                        { name: 'example_second', tables: [LISTED_TABLE, 'rates']}
                    ]
                }
            });

            const { resources } = tables.resources.permissionsOfFunction(INGEST_HANDLER).allowed.granting('glue:GetTable');

            expect(resources).toEqual(
                sortedUnique([
                    GLUE_CATALOG_ARN,
                    glueDatabaseArn('example_first'),
                    glueTableArn('example_first', LISTED_TABLE),
                    glueDatabaseArn('example_second'),
                    glueTableArn('example_second', LISTED_TABLE),
                    glueTableArn('example_second', 'rates')
                ])
            );
        });
    });

    describe('denying glue deletion', () => {
        it.each(EVERY_FUNCTION)('keeps denying the deletions to the $name function on every resource', ({ handler }) => {
            const { denied } = fixture.resources.permissionsOfFunction(handler);

            expect(denied.size).toBe(1);
            expect(denied.actions).toEqual(sortedUnique(GLUE_DENIED_ACTIONS));
            expect(denied.resources).toEqual(['*']);
        });
    });

    describe('functions that have no Glue access', () => {
        it.each(FUNCTIONS_WITHOUT_GLUE_ACCESS)('allows the $name function no Glue action', ({ handler }) => {
            expect(fixture.resources.permissionsOfFunction(handler).allowed.servicing('glue').size).toBe(0);
        });
    });
});
