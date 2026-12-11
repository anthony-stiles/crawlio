import { App, Stack } from 'aws-cdk-lib';
import { EventBus, IEventBus } from 'aws-cdk-lib/aws-events';
import { Effect, PolicyDocument, PolicyStatement, PolicyStatementProps, Role, ServicePrincipal } from 'aws-cdk-lib/aws-iam';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { IFunction } from 'aws-cdk-lib/aws-lambda';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioCatalogDatabase } from '../lib';
import { ManagedPolicyQuota } from '../lib/ManagedPolicyQuota';
import { RolePolicyPacker } from '../lib/RolePolicyPacker';
import { WorstCasePolicySize } from '../lib/WorstCasePolicySize';
import { cdkJsonContext } from './support/CdkJsonContext';
import { GLUE_DENIED_ACTIONS, GLUE_READ_ACTIONS, GLUE_WRITE_ACTIONS } from './support/CrawlioContract';
import { createFixture, CrawlioFixture, FixtureOverrides } from './support/CrawlioFixture';
import {
    APPLY_PARTITION_HANDLER,
    INGEST_HANDLER,
    LIST_TABLES_HANDLER,
    PLAN_TABLE_HANDLER,
    SUMMARIZE_RUN_HANDLER
} from './support/CrawlioFunctions';
import { lambdaFunctionOf } from './support/CrawlioLambdaFunctions';
import { CrawlioTestProps } from './support/CrawlioTestProps';
import { GlueAllowances } from './support/GlueAllowances';
import { glueTableArn } from './support/GlueArns';
import { catalogOf, countFromOne, databaseNamesOf } from './support/GlueCatalogs';
import { GluePieces, glueResourcesOf } from './support/GluePieces';
import {
    allowingObjectReads,
    allowingObjectReadsInGroups,
    bucketsInStack,
    literalObjectArns,
    tokenObjectArns
} from './support/LaterGrants';
import { worstCaseSizeOf } from './support/PolicyDocumentSize';
import {
    DEFAULT_MANAGED_POLICY_QUOTA,
    INLINE_POLICIES_SIZE_LIMIT,
    MANAGED_POLICY_SIZE_LIMIT,
    PolicyLimits
} from './support/PolicyLimits';
import { SynthesisOutcome } from './support/SynthesisOutcome';
import { TableCountBoundary } from './support/TableCountBoundary';
import { asObject, JsonValue, sortedUnique } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

interface AppScenario {
    readonly name: string;
    createApp(): App;
}

interface GlueFunction {
    readonly name: string;
    readonly handler: string;
    readonly actions: readonly string[];
}

interface LaterGrantTarget {
    readonly name: string;
    readonly handler: string;
    readonly functionName: RegExp;
}

interface LaterGrantScenario {
    readonly name: string;
    grantTo(lambda: IFunction, stack: Stack): readonly string[];
}

interface FixtureVariant {
    readonly name: string;
    readonly overrides: FixtureOverrides;
}

const SYNTHESIS_TIMEOUT_MS = 60_000;
const MAXIMUM_NAME_LENGTH = 255;
const LATER_GRANTS_RESERVE = 1024;
const INLINE_CAPACITY = INLINE_POLICIES_SIZE_LIMIT - LATER_GRANTS_RESERVE;
const EXCLUSIVE_DATABASE_COUNT = 140;

const LISTED_FIRST = 'example_listed_first';
const OWNED_FIRST = 'example_owned';
const OWNED_LISTED_LOOKALIKE = 'example_owned_listed';
const OWNED_SECOND = 'example_owned_second';
const LISTED_LAST = 'example_listed_last';
const MIXED_CATALOG: readonly CrawlioCatalogDatabase[] = [
    { name: LISTED_FIRST, tables: ['inventory', 'rates']},
    { name: OWNED_FIRST, exclusive: true },
    { name: OWNED_LISTED_LOOKALIKE, tables: ['orders']},
    { name: OWNED_SECOND, exclusive: true },
    { name: LISTED_LAST, tables: ['audit']}
];
const EXCLUSIVE_OF_MIXED_CATALOG = [OWNED_FIRST, OWNED_SECOND];

const WRITING_ACTIONS = [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS];
const GLUE_FUNCTIONS: readonly GlueFunction[] = [
    { name: 'ingest', handler: INGEST_HANDLER, actions: WRITING_ACTIONS },
    { name: 'apply_partition', handler: APPLY_PARTITION_HANDLER, actions: WRITING_ACTIONS },
    { name: 'plan_table', handler: PLAN_TABLE_HANDLER, actions: GLUE_READ_ACTIONS }
];
const EVERY_FUNCTION_HANDLER = [INGEST_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, APPLY_PARTITION_HANDLER, SUMMARIZE_RUN_HANDLER];

const PLAIN_APP: AppScenario = { name: 'a plain app', createApp: () => new App() };
const APP_WITH_CDK_JSON_CONTEXT: AppScenario = { name: 'an app with the cdk.json context', createApp: () => new App({ context: cdkJsonContext() }) };

const PACKED_CATALOG = catalogOf(10, 40, 2);

const REJECTED_GLUE_NAMES: readonly (readonly [string, string])[] = [
    ['no characters', ''],
    ['a leading space', ' inventory'],
    ['a trailing space', 'inventory '],
    ['nothing but a space', ' '],
    ['a trailing newline', 'inventory\n'],
    ['a trailing tab', 'inventory\t'],
    ['a trailing carriage return', 'inventory\r'],
    ['a no-break space', 'inventory\u00a0'],
    ['a Latin-1 letter', 'invent\u00f3rio'],
    ['a CJK character', 'inventory_\u65e5\u672c'],
    ['an emoji', 'inventory_\u{1f4a5}'],
    ['a full-width letter', '\uff49nventory'],
    ['an uppercase letter', 'INVENTORY'],
    ['a hyphen', 'inventory-2'],
    ['a dot', 'inventory.v2'],
    ['256 characters', 'a'.repeat(MAXIMUM_NAME_LENGTH + 1)]
];
const ACCEPTED_LONG_NAMES: readonly (readonly [string, string])[] = [
    ['255 letters', 'a'.repeat(MAXIMUM_NAME_LENGTH)],
    ['255 digits', '7'.repeat(MAXIMUM_NAME_LENGTH)],
    ['255 underscores', '_'.repeat(MAXIMUM_NAME_LENGTH)]
];

const FIXTURE_VARIANTS: readonly FixtureVariant[] = [
    { name: 'a small catalog', overrides: {}},
    { name: 'a catalog that packs the inline policy to its capacity', overrides: { catalog: { databases: PACKED_CATALOG }}}
];
const LATER_GRANT_TARGETS: readonly LaterGrantTarget[] = [
    { name: 'ingest', handler: INGEST_HANDLER, functionName: /ingest/i },
    { name: 'apply_partition', handler: APPLY_PARTITION_HANDLER, functionName: /apply.?partition/i },
    { name: 'plan_table', handler: PLAN_TABLE_HANDLER, functionName: /plan.?table/i },
    { name: 'list_tables', handler: LIST_TABLES_HANDLER, functionName: /list.?tables/i }
];
const BULKY_LATER_GRANTS: readonly LaterGrantScenario[] = [
    {
        name: '300 literal ARNs in one statement',
        grantTo: (lambda) => grantObjectReads(lambda, literalObjectArns(300))
    },
    {
        name: '120 same-stack bucket ARNs in one statement',
        grantTo: (lambda, stack) => grantObjectReads(lambda, tokenObjectArns(bucketsInStack(stack, 120)))
    },
    {
        name: '30 statements of 10 literal ARNs each',
        grantTo: (lambda) => grantObjectReadsInGroups(lambda, literalObjectArns(300), 10)
    },
    {
        name: '40 statements of 3 same-stack bucket ARNs each',
        grantTo: (lambda, stack) => grantObjectReadsInGroups(lambda, tokenObjectArns(bucketsInStack(stack, 120)), 3)
    },
    {
        name: 'a read grant on each of 60 same-stack buckets',
        grantTo: (lambda, stack) =>
            bucketsInStack(stack, 60).flatMap((bucket) => {
                bucket.grantRead(lambda);

                return [bucket.bucketArn, bucket.arnForObjects('*')];
            })
    }
];
const SMALL_LATER_GRANTS: readonly LaterGrantScenario[] = [
    { name: 'one literal ARN', grantTo: (lambda) => grantObjectReads(lambda, literalObjectArns(1)) },
    {
        name: 'four same-stack bucket ARNs of about 600 characters',
        grantTo: (lambda, stack) => grantObjectReads(lambda, tokenObjectArns(bucketsInStack(stack, 4)))
    },
    {
        name: 'six same-stack bucket ARNs of about 900 characters',
        grantTo: (lambda, stack) => grantObjectReads(lambda, tokenObjectArns(bucketsInStack(stack, 6)))
    }
];

const PREFIX_BUCKET_NAMES = ['example-prefix-heavy-landing', 'example-prefix-heavy-curated', 'example-prefix-heavy-reporting'];
const PREFIXES_PER_BUCKET = 40;
const PREFIX_HEAVY_DATABASE_COUNT = 60;
const PREFIX_HEAVY_TABLES_PER_DATABASE = 3;
const PREFIX_HEAVY_EXCLUSIVE_COUNT = 5;
const PREFIX_HEAVY_KEY_ARNS = [
    'arn:aws:kms:us-east-1:123456789012:key/mrk-0f3a9c1b7d2e4a5f8b6c9d0e1f2a3b4c',
    'arn:aws:kms:us-east-1:123456789012:key/mrk-a1b2c3d4e5f60718293a4b5c6d7e8f90'
];
const PREFIX_HEAVY_EVENT_BUS_NAMES = ['crawlio-prefix-events', 'default'];

function grantObjectReads(lambda: IFunction, resources: readonly string[]): readonly string[] {
    lambda.addToRolePolicy(allowingObjectReads(resources));

    return resources;
}

function grantObjectReadsInGroups(lambda: IFunction, resources: readonly string[], groupSize: number): readonly string[] {
    allowingObjectReadsInGroups(resources, groupSize).forEach((statement) => lambda.addToRolePolicy(statement));

    return resources;
}

function functionOf(fixture: CrawlioFixture, handler: string): IFunction {
    return handler === INGEST_HANDLER ? fixture.crawlio.ingestFunction : lambdaFunctionOf(fixture.crawlio, handler);
}

function rejectionOf(databases: readonly CrawlioCatalogDatabase[]): string {
    return messageThrownBy(() => createFixture({ catalog: { databases }}));
}

function validDatabases(count: number): CrawlioCatalogDatabase[] {
    return countFromOne(count).map((number) => ({ name: `example_valid_${number}`, tables: ['inventory']}));
}

function afterValidDatabases(database: CrawlioCatalogDatabase): CrawlioCatalogDatabase[] {
    return [...validDatabases(2), database];
}

function afterValidTables(table: string): CrawlioCatalogDatabase[] {
    return [...validDatabases(1), { name: 'example_valid_tables', tables: ['one', 'two', 'three', table]}];
}

function reversed(databases: readonly CrawlioCatalogDatabase[]): CrawlioCatalogDatabase[] {
    return [...databases]
        .reverse()
        .map((database) => (database.tables === undefined ? database : { ...database, tables: [...database.tables].reverse() }));
}

function longName(prefix: string): string {
    return prefix.padEnd(MAXIMUM_NAME_LENGTH, 'x');
}

function resourcesLostBy(outcome: SynthesisOutcome, fixture: CrawlioFixture, handler: string, added: readonly string[]): string[] {
    if (outcome.failed) {
        return [];
    }
    const granted = new Set(fixture.resources.permissionsOfFunction(handler).allowed.resources);

    return added.map((resource) => fixture.canonical(resource)).filter((resource) => !granted.has(resource));
}

function readingFrom(resources: readonly string[], overrides: Partial<PolicyStatementProps> = {}): PolicyStatement {
    return new PolicyStatement({ actions: ['s3:GetObject'], resources: [...resources], ...overrides });
}

function packerBench(managedPolicyQuota?: number): { readonly stack: Stack; readonly packer: RolePolicyPacker } {
    const stack = new Stack(new App(), 'PackerStack');

    return { stack, packer: new RolePolicyPacker(new WorstCasePolicySize(stack), new ManagedPolicyQuota(managedPolicyQuota)) };
}

function resourcesOfStatementJson(statement: PolicyStatement): JsonValue[] {
    const { Resource: resource } = asObject(statement.toStatementJson());

    return Array.isArray(resource) ? resource : [resource];
}

function prefixesOf(bucketNumber: number): string[] {
    return countFromOne(PREFIXES_PER_BUCKET).map((tableNumber) => `warehouse/domain_${bucketNumber}/table_${tableNumber}/`);
}

function prefixHeavyProps(stack: Stack): Partial<CrawlioTestProps> {
    const eventBuses: IEventBus[] = PREFIX_HEAVY_EVENT_BUS_NAMES.map((name, index) => EventBus.fromEventBusName(stack, `EventBus${index}`, name));
    const dataEncryptionKeys: IKey[] = PREFIX_HEAVY_KEY_ARNS.map((arn, index) => Key.fromKeyArn(stack, `DataKey${index}`, arn));

    return {
        dataLocations: PREFIX_BUCKET_NAMES.map((name, index) => ({
            bucket: Bucket.fromBucketName(stack, `PrefixBucket${index}`, name),
            prefixes: prefixesOf(index + 1)
        })),
        catalog: { databases: catalogOf(PREFIX_HEAVY_DATABASE_COUNT, PREFIX_HEAVY_TABLES_PER_DATABASE, PREFIX_HEAVY_EXCLUSIVE_COUNT) },
        eventBuses,
        dataEncryptionKeys
    };
}

describe('Glue policy packing edge cases', () => {
    describe('exclusive and listed databases', () => {
        it.each([0, 2])('rejects an exclusive database at position %i that lists an empty tables key, saying to drop one of them', (position) => {
            const databases = [...validDatabases(position), { name: 'example_owned_empty', exclusive: true, tables: []}];

            const message = rejectionOf(databases);

            expect(message).toContain(`catalog.databases[${position}]`);
            expect(message).toContain('exclusive');
            expect(message).toContain('tables');
            expect(message).toMatch(/drop/i);
        });

        describe('a catalog that mixes exclusive and listed databases', () => {
            let fixture: CrawlioFixture;
            let allowances: GlueAllowances;

            beforeAll(() => {
                fixture = createFixture({ catalog: { databases: MIXED_CATALOG }});
                allowances = GlueAllowances.inTemplate(fixture.resources);
            });

            it.each(GLUE_FUNCTIONS)('gives the $name function the table wildcard of the exclusive databases and the exact tables of the listed ones', ({ handler, actions }) => {
                const { resourcesByAction } = fixture.resources.permissionsOfFunction(handler).allowed;
                const expected = sortedUnique(glueResourcesOf(MIXED_CATALOG));

                expect(Object.fromEntries(actions.map((action) => [action, resourcesByAction[action]]))).toEqual(
                    Object.fromEntries(actions.map((action) => [action, expected]))
                );
            });

            it('allows a wildcard only on the tables of the exclusive databases', () => {
                expect(allowances.wildcardResources).toEqual(sortedUnique(EXCLUSIVE_OF_MIXED_CATALOG.map((name) => glueTableArn(name, '*'))));
            });

            it.each(EXCLUSIVE_OF_MIXED_CATALOG)('allows any table of the exclusive database %s', (database) => {
                expect(allowances.isAllowedOn(glueTableArn(database, 'created_later'))).toBe(true);
            });

            it.each([
                ['a table missing from a listed database', glueTableArn(LISTED_FIRST, 'payments')],
                ['the table wildcard of a listed database', glueTableArn(LISTED_FIRST, '*')],
                ['a table of a listed database whose name extends an exclusive one', glueTableArn(OWNED_LISTED_LOOKALIKE, 'payments')],
                ['a table of a database whose name starts like an exclusive one', glueTableArn('example_owned_other', 'orders')],
                ['a table of a database named like the start of an exclusive one', glueTableArn('example', 'orders')]
            ])('allows no Glue action on %s', (_label, arn) => {
                expect(allowances.actionsAllowedOn(arn)).toEqual([]);
            });

            it.each([
                ['the first listed table', glueTableArn(LISTED_FIRST, 'inventory')],
                ['the last listed table', glueTableArn(LISTED_LAST, 'audit')],
                ['the table of the listed lookalike', glueTableArn(OWNED_LISTED_LOOKALIKE, 'orders')]
            ])('still allows Glue actions on %s', (_label, arn) => {
                expect(allowances.isAllowedOn(arn)).toBe(true);
            });
        });
    });

    describe.each([PLAIN_APP, APP_WITH_CDK_JSON_CONTEXT])('a Glue grant split across the inline and the managed policies in $name', (scenario) => {
        let fixture: CrawlioFixture;

        beforeAll(() => {
            fixture = createFixture({ catalog: { databases: PACKED_CATALOG }}, scenario.createApp());
        }, SYNTHESIS_TIMEOUT_MS);

        describe.each(GLUE_FUNCTIONS)('the $name role', ({ handler, actions }) => {
            let pieces: GluePieces;

            beforeAll(() => {
                pieces = new GluePieces(fixture.resources.permissionsOfFunction(handler));
            });

            it('holds a piece of the grant inline and further pieces in managed policies', () => {
                expect(pieces.inline).toHaveLength(1);
                expect(pieces.managed.length).toBeGreaterThanOrEqual(1);
            });

            it('grants every Glue resource exactly once across all of its policies', () => {
                expect([...pieces.resources].sort()).toEqual([...glueResourcesOf(PACKED_CATALOG)].sort());
            });

            it('keeps the full action list in every piece', () => {
                const expectedActions = sortedUnique(actions);

                expect(pieces.all.map((piece) => [...piece.actions].sort())).toEqual(pieces.all.map(() => expectedActions));
            });

            it('keeps the Allow effect and no condition in every piece', () => {
                expect(pieces.all.map(({ effect }) => effect)).toEqual(pieces.all.map(() => 'Allow'));
                expect(pieces.all.map((piece) => piece.conditionsByOperator)).toEqual(pieces.all.map(() => ({})));
            });

            it('keeps the deletion denial whole on every resource', () => {
                const { denied } = fixture.resources.permissionsOfFunction(handler);

                expect(denied.size).toBe(1);
                expect(denied.actions).toEqual(sortedUnique(GLUE_DENIED_ACTIONS));
                expect(denied.resources).toEqual(['*']);
            });

            it('stays within the policy limits', () => {
                expect(new PolicyLimits(fixture.resources).violations).toEqual([]);
            });
        });
    });

    describe('a Glue grant of 255 character names split across policies', () => {
        const longDatabase = longName('example_long_database_');
        const databases: readonly CrawlioCatalogDatabase[] = [
            { name: longDatabase, tables: countFromOne(30).map((number) => longName(`example_long_table_${number}_`)) },
            { name: 'example_short', tables: ['inventory']}
        ];
        let fixture: CrawlioFixture;

        beforeAll(() => {
            fixture = createFixture({ catalog: { databases }});
        }, SYNTHESIS_TIMEOUT_MS);

        it.each(GLUE_FUNCTIONS)('grants every resource exactly once to the $name function', ({ handler }) => {
            const pieces = new GluePieces(fixture.resources.permissionsOfFunction(handler));

            expect([...pieces.resources].sort()).toEqual([...glueResourcesOf(databases)].sort());
            expect(pieces.managed.length).toBeGreaterThanOrEqual(1);
        });

        it('stays within the policy limits', () => {
            expect(new PolicyLimits(fixture.resources).violations).toEqual([]);
        });
    });

    describe('the packer on its own', () => {
        it('keeps statements that fit inline untouched and in their original order', () => {
            const statements = [readingFrom(literalObjectArns(90)), readingFrom(literalObjectArns(1)), readingFrom(literalObjectArns(50))];

            const packed = packerBench().packer.pack('ingest', statements);

            expect(packed.managed).toEqual([]);
            expect(packed.inline.map((statement, position) => statement === statements[position])).toEqual([true, true, true]);
        });

        it('keeps the sid, effect, actions and conditions on every piece of a split statement and loses no resource', () => {
            const resources = literalObjectArns(400);
            const denial = readingFrom(resources, {
                sid: 'DenyOutsideNetwork',
                effect: Effect.DENY,
                actions: ['s3:GetObject', 's3:PutObject'],
                conditions: { StringNotEquals: { 'aws:SourceVpc': 'vpc-0123456789abcdef0' }}
            });

            const packed = packerBench().packer.pack('ingest', [denial]);

            const pieces = [...packed.inline, ...packed.managed.flat()];
            expect(pieces.length).toBeGreaterThanOrEqual(2);
            expect(pieces.flatMap(resourcesOfStatementJson)).toEqual(resources);
            pieces.forEach((piece) => {
                const { Sid: sid, Effect: effect, Action: actions, Condition: condition } = asObject(piece.toStatementJson());
                expect({ sid, effect, actions, condition }).toEqual({
                    sid: 'DenyOutsideNetwork',
                    effect: 'Deny',
                    actions: ['s3:GetObject', 's3:PutObject'],
                    condition: { StringNotEquals: { 'aws:SourceVpc': 'vpc-0123456789abcdef0' }}
                });
            });
        });

        it('places at most one piece of a split statement in each policy so that no policy repeats a sid', () => {
            const denial = readingFrom(literalObjectArns(400), { sid: 'DenyOutsideNetwork', effect: Effect.DENY });

            const packed = packerBench().packer.pack('ingest', [denial]);

            const sidsPerPolicy = [packed.inline, ...packed.managed].map((statements) => statements.map(({ sid }) => sid));
            expect(sidsPerPolicy.length).toBeGreaterThanOrEqual(2);
            sidsPerPolicy.forEach((sids) => expect(sids).toEqual(['DenyOutsideNetwork']));
        });

        it('fills the inline policy up to its capacity before it opens a managed policy and fills none beyond its worst case size', () => {
            const { stack, packer } = packerBench();
            const statement = readingFrom(tokenObjectArns(bucketsInStack(stack, 150)));

            const { inline, managed } = packer.pack('ingest', [statement]);

            const worstCaseSizes = [inline, ...managed].map((statements) => worstCaseSizeOf(stack.resolve(new PolicyDocument({ statements: [...statements]}))));
            const [inlineSize, ...managedSizes] = worstCaseSizes;
            expect(inlineSize).toBeLessThanOrEqual(INLINE_CAPACITY);
            expect(inlineSize).toBeGreaterThan(INLINE_CAPACITY - 200);
            expect(managedSizes.length).toBeGreaterThanOrEqual(1);
            expect(managedSizes.filter((size) => size > MANAGED_POLICY_SIZE_LIMIT)).toEqual([]);
        });

        it('fails with the overflow error instead of looping when one resource is larger than any policy', () => {
            const enormous = readingFrom([`arn:aws:s3:::example-bucket/${'k'.repeat(INLINE_CAPACITY)}`]);

            const message = messageThrownBy(() => packerBench().packer.pack('ingest', [enormous]));

            expect(message).toContain('ingest');
            expect(message).toContain('managedPolicyQuota');
        });

        it('fails with the overflow error when the actions alone are larger than any policy', () => {
            const sprawling = new PolicyStatement({ actions: countFromOne(700).map((number) => `s3:ExampleAction${number}`), resources: ['*']});

            const message = messageThrownBy(() => packerBench().packer.pack('plan_table', [sprawling]));

            expect(message).toContain('plan_table');
            expect(message).toContain('managedPolicyQuota');
        });

        it('fails naming a quota of 1 as soon as the inline policy overflows', () => {
            const message = messageThrownBy(() => packerBench(1).packer.pack('ingest', [readingFrom(literalObjectArns(400))]));

            expect(message).toContain('managedPolicyQuota 1');
        });

        it('keeps a statement that has no resources, such as one with notResources', () => {
            const protection = new PolicyStatement({ effect: Effect.DENY, actions: ['s3:*'], notResources: ['arn:aws:s3:::example-protected/*']});

            const packed = packerBench().packer.pack('ingest', [protection]);

            expect(packed.inline).toEqual([protection]);
        });
    });

    describe('determinism', () => {
        const catalog = catalogOf(6, 40, 1);

        it('synthesizes identical templates from the same props', () => {
            const first = createFixture({ catalog: { databases: catalog }}).template.toJSON();
            const second = createFixture({ catalog: { databases: catalog }}).template.toJSON();

            expect(second).toEqual(first);
        }, SYNTHESIS_TIMEOUT_MS);

        it.each(GLUE_FUNCTIONS)('gives the $name function the same Glue resources however the catalog is ordered', ({ handler }) => {
            const inOrder = createFixture({ catalog: { databases: catalog }});
            const reordered = createFixture({ catalog: { databases: reversed(catalog) }});

            const grantedBy = (fixture: CrawlioFixture): string[] => new GluePieces(fixture.resources.permissionsOfFunction(handler)).resources.sort();

            expect(grantedBy(reordered)).toEqual(grantedBy(inOrder));
            expect(new PolicyLimits(reordered.resources).violations).toEqual([]);
        }, SYNTHESIS_TIMEOUT_MS);
    });

    describe('grants added after construction', () => {
        describe.each(FIXTURE_VARIANTS)('on $name', (variant) => {
            describe.each(LATER_GRANT_TARGETS)('to the $name function', (target) => {
                it.each(BULKY_LATER_GRANTS)('keeps the role within the policy limits or fails naming the function and the limit when granting $name', (scenario) => {
                    const fixture = createFixture(variant.overrides);
                    let added: readonly string[] = [];

                    const outcome = SynthesisOutcome.after(fixture, () => {
                        added = scenario.grantTo(functionOf(fixture, target.handler), fixture.stack);
                    });

                    expect(outcome.reasonsToReject(target.functionName)).toEqual([]);
                    expect(resourcesLostBy(outcome, fixture, target.handler, added)).toEqual([]);
                }, SYNTHESIS_TIMEOUT_MS);

                it.each(SMALL_LATER_GRANTS)('accepts a small grant of $name within the policy limits', (scenario) => {
                    const fixture = createFixture(variant.overrides);
                    let added: readonly string[] = [];

                    const outcome = SynthesisOutcome.after(fixture, () => {
                        added = scenario.grantTo(functionOf(fixture, target.handler), fixture.stack);
                    });

                    expect(outcome.errors).toEqual([]);
                    expect(outcome.violations).toEqual([]);
                    expect(resourcesLostBy(outcome, fixture, target.handler, added)).toEqual([]);
                }, SYNTHESIS_TIMEOUT_MS);
            });
        });

        it('leaves CDK policy splitting on for a role outside the Crawlio functions', () => {
            const fixture = createFixture();
            const unrelated = new Role(fixture.stack, 'UnrelatedRole', { assumedBy: new ServicePrincipal('lambda.amazonaws.com') });
            allowingObjectReadsInGroups(literalObjectArns(300), 10).forEach((statement) => unrelated.addToPolicy(statement));

            expect(new PolicyLimits(fixture.resources).violations).toEqual([]);
        });
    });

    describe(`${EXCLUSIVE_DATABASE_COUNT} exclusive databases`, () => {
        let fixture: CrawlioFixture;
        const databases = catalogOf(EXCLUSIVE_DATABASE_COUNT, 0, EXCLUSIVE_DATABASE_COUNT);

        beforeAll(() => {
            fixture = createFixture({ catalog: { databases }});
        }, SYNTHESIS_TIMEOUT_MS);

        it('fit the default quota within every policy limit', () => {
            expect(new PolicyLimits(fixture.resources).violations).toEqual([]);
            expect(new PolicyLimits(fixture.resources).largestManagedPolicyCount).toBeLessThanOrEqual(DEFAULT_MANAGED_POLICY_QUOTA);
        });

        it.each(GLUE_FUNCTIONS)('give the $name function the catalog, each database and its table wildcard and nothing else', ({ handler }) => {
            const pieces = new GluePieces(fixture.resources.permissionsOfFunction(handler));

            expect([...pieces.resources].sort()).toEqual([...glueResourcesOf(databases)].sort());
        });

        it('grant no table ARN other than the wildcard of each database', () => {
            const tableArns = fixture.resources
                .permissionsOfFunction(INGEST_HANDLER)
                .allowed.granting('glue:GetTable')
                .resources.filter((resource) => resource.includes(':table/'));

            expect(tableArns).toEqual(sortedUnique(databaseNamesOf(EXCLUSIVE_DATABASE_COUNT).map((name) => glueTableArn(name, '*'))));
        });
    });

    describe('managedPolicyQuota of 1', () => {
        it('keeps the default catalog inline with no managed policy of its own on any role', () => {
            const { resources } = createFixture({ managedPolicyQuota: 1 });

            const attached = EVERY_FUNCTION_HANDLER.map((handler) => {
                const permissions = resources.permissionsOfFunction(handler);

                return { handler, managedPolicies: permissions.managedPolicies.length, managedPolicyCount: permissions.managedPolicyCount };
            });

            expect(attached).toEqual(EVERY_FUNCTION_HANDLER.map((handler) => ({ handler, managedPolicies: 0, managedPolicyCount: 1 })));
            expect(new PolicyLimits(resources, 1).violations).toEqual([]);
        });

        it('fails with the overflow error naming the function when the catalog needs a managed policy', () => {
            const message = messageThrownBy(() => createFixture({ catalog: { databases: catalogOf(1, 150) }, managedPolicyQuota: 1 }));

            expect(message).toContain('managedPolicyQuota 1');
            expect(message).toMatch(/ingest|apply.?partition|plan.?table/i);
            expect(message).toMatch(/split/i);
        });

        describe('the largest catalog of one database that fits', () => {
            const boundary = TableCountBoundary.withQuota(1);
            let largest = 0;
            let fitting: ReturnType<TableCountBoundary['fittedAt']>;
            let overflow = '';

            beforeAll(() => {
                largest = boundary.largestFittingTableCount();
                fitting = boundary.fittedAt(largest);
                overflow = boundary.overflowAt(largest + 1);
            }, SYNTHESIS_TIMEOUT_MS);

            it('holds at least a quarter of what the inline policy could hold', () => {
                expect(largest).toBeGreaterThanOrEqual(boundary.minimumExpectedTableCount);
            });

            it('stays within every policy limit with no managed policy of its own', () => {
                expect(new PolicyLimits(fitting, 1).violations).toEqual([]);
                expect(EVERY_FUNCTION_HANDLER.map((handler) => fitting.permissionsOfFunction(handler).managedPolicies)).toEqual(
                    EVERY_FUNCTION_HANDLER.map(() => [])
                );
            });

            it('fails naming managedPolicyQuota when one more table is listed', () => {
                expect(overflow).toContain('managedPolicyQuota 1');
            });
        });
    });

    describe('Glue names', () => {
        describe.each(REJECTED_GLUE_NAMES)('a name with %s', (_label, name) => {
            it('is rejected as a database name, naming the position and the value', () => {
                const message = rejectionOf(afterValidDatabases({ name, tables: ['inventory']}));

                expect(message).toContain('catalog.databases[2]');
                expect(message).toContain(name);
            });

            it('is rejected as the name of an exclusive database, naming the position', () => {
                expect(rejectionOf(afterValidDatabases({ name, exclusive: true }))).toContain('catalog.databases[2]');
            });

            it('is rejected as a table name, naming the database and table positions and the value', () => {
                const message = rejectionOf(afterValidTables(name));

                expect(message).toContain('catalog.databases[1].tables[3]');
                expect(message).toContain(name);
            });
        });

        describe.each(ACCEPTED_LONG_NAMES)('a name of %s', (_label, name) => {
            it('is accepted as a database name, an exclusive database name and a table name', () => {
                expect(() =>
                    createFixture({
                        catalog: {
                            databases: [
                                { name, tables: [name]},
                                { name: `b${name.slice(1)}`, exclusive: true }
                            ]
                        }
                    })
                ).not.toThrow();
            });
        });
    });

    describe('many data location prefixes together with a large catalog', () => {
        const heavyCatalog = catalogOf(PREFIX_HEAVY_DATABASE_COUNT, PREFIX_HEAVY_TABLES_PER_DATABASE, PREFIX_HEAVY_EXCLUSIVE_COUNT);
        const prefixCount = PREFIX_BUCKET_NAMES.length * PREFIXES_PER_BUCKET;
        let fixture: CrawlioFixture;

        beforeAll(() => {
            fixture = createFixture(prefixHeavyProps);
        }, SYNTHESIS_TIMEOUT_MS);

        it('stays within every policy limit and the default managed policy quota', () => {
            expect(new PolicyLimits(fixture.resources).violations).toEqual([]);
            expect(new PolicyLimits(fixture.resources).largestManagedPolicyCount).toBeLessThanOrEqual(DEFAULT_MANAGED_POLICY_QUOTA);
        });

        it.each(GLUE_FUNCTIONS)('still grants the $name function every Glue resource exactly once', ({ handler }) => {
            const pieces = new GluePieces(fixture.resources.permissionsOfFunction(handler));

            expect([...pieces.resources].sort()).toEqual([...glueResourcesOf(heavyCatalog)].sort());
        });

        it.each([
            ['ingest', INGEST_HANDLER, prefixCount],
            ['apply_partition', APPLY_PARTITION_HANDLER, prefixCount],
            ['plan_table', PLAN_TABLE_HANDLER, 0]
        ])('lets the %s function read object versions of exactly %i prefixes', (_name, handler, expectedCount) => {
            const readable = fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:GetObjectVersion');

            expect(readable.resources).toHaveLength(expectedCount);
        });

        it.each([
            ['ingest', INGEST_HANDLER],
            ['apply_partition', APPLY_PARTITION_HANDLER],
            ['plan_table', PLAN_TABLE_HANDLER]
        ])('lets the %s function list every prefix of every bucket exactly once', (_name, handler) => {
            const listed = fixture.resources
                .permissionsOfFunction(handler)
                .allowed.granting('s3:ListBucket')
                .all.flatMap((statement) => statement.conditionValuesUnderAnyOperator('s3:prefix'));

            expect(listed.sort()).toEqual(
                PREFIX_BUCKET_NAMES.flatMap((_bucket, index) => prefixesOf(index + 1).flatMap((prefix) => [prefix, `${prefix}*`])).sort()
            );
        });

        it('keeps the key and event bus grants of the ingest function', () => {
            const { resourcesByAction } = fixture.resources.permissionsOfFunction(INGEST_HANDLER).allowed;

            expect(resourcesByAction['kms:Decrypt']).toHaveLength(PREFIX_HEAVY_KEY_ARNS.length);
            expect(resourcesByAction['events:PutEvents']).toHaveLength(PREFIX_HEAVY_EVENT_BUS_NAMES.length);
        });
    });
});
