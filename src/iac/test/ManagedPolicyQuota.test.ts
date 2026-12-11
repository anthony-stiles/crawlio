import { CrawlioCatalogDatabase } from '../lib';
import { createFixture } from './support/CrawlioFixture';
import { INGEST_HANDLER } from './support/CrawlioFunctions';
import { CrawlioResources } from './support/CrawlioResources';
import { GlueAllowances } from './support/GlueAllowances';
import { glueTableArn } from './support/GlueArns';
import { catalogOf, tableNamesOf } from './support/GlueCatalogs';
import {
    DEFAULT_MANAGED_POLICY_QUOTA,
    PolicyLimits,
    roleCapacityOf,
    worstCaseGlueDemandOf
} from './support/PolicyLimits';
import { BOUNDARY_DATABASE, TableCountBoundary } from './support/TableCountBoundary';
import { messageThrownBy } from './support/ThrownMessage';

const SCALE_TIMEOUT_MS = 60000;
const DATABASE_COUNT = 140;
const TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_DEFAULT = 5;
const TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_MAXIMUM = 12;
const MAXIMUM_MANAGED_POLICY_QUOTA = 20;
const SMALL_QUOTAS = [2, 3];
const REJECTED_QUOTAS = [0, -1, 21, 100, 2.5, NaN, Infinity, -Infinity];
const ACCEPTED_QUOTAS = [1, 10, 20];

const OVERFLOW_GUIDANCE: readonly (readonly [string, RegExp])[] = [
    ['the function or role that overflowed', /ingest|apply.?partition|plan.?table/i],
    ['splitting the deployment', /split/i],
    ['disjoint deployments', /disjoint/i],
    ['grouping by database', /database/i],
    ['a Crawlio construct per group', /construct/i],
    ['a config per group', /config/i],
    ['a queue per group', /queue/i],
    ['an SNS subscription per group', /SNS/],
    ['filtering the subscription on the key prefix', /prefix/i]
];

const BOUNDARIES: readonly (readonly [string, TableCountBoundary])[] = [
    ['the default quota', TableCountBoundary.withDefaultQuota()],
    ...SMALL_QUOTAS.map((quota): readonly [string, TableCountBoundary] => [`quota ${quota}`, TableCountBoundary.withQuota(quota)])
];

function scaleCatalog(tablesPerDatabase: number): CrawlioCatalogDatabase[] {
    return catalogOf(DATABASE_COUNT, tablesPerDatabase);
}

function resourcesWith(databases: readonly CrawlioCatalogDatabase[], managedPolicyQuota?: number): CrawlioResources {
    return createFixture({
        catalog: { databases },
        ...(managedPolicyQuota === undefined ? {} : { managedPolicyQuota })
    }).resources;
}

function overflowWith(databases: readonly CrawlioCatalogDatabase[], managedPolicyQuota?: number): string {
    return messageThrownBy(() => resourcesWith(databases, managedPolicyQuota));
}

function expectNoWildcardGlueAllow(resources: CrawlioResources): void {
    expect(GlueAllowances.inTemplate(resources).wildcardResources).toEqual([]);
}

describe('managedPolicyQuota', () => {
    describe('the prop', () => {
        it.each(REJECTED_QUOTAS)('rejects %s naming the prop and the value', (managedPolicyQuota) => {
            const message = messageThrownBy(() => createFixture({ managedPolicyQuota }));

            expect(message).toContain('managedPolicyQuota');
            expect(message).toContain(String(managedPolicyQuota));
        });

        it.each(ACCEPTED_QUOTAS)('accepts %i', (managedPolicyQuota) => {
            expect(() => createFixture({ managedPolicyQuota })).not.toThrow();
        });

        it('leaves a catalog that fits unchanged whether the quota is omitted or set to its default', () => {
            const catalog = scaleCatalog(2);

            const omitted = createFixture({ catalog: { databases: catalog }}).template.toJSON();
            const explicit = createFixture({ catalog: { databases: catalog }, managedPolicyQuota: DEFAULT_MANAGED_POLICY_QUOTA }).template.toJSON();

            expect(explicit).toEqual(omitted);
        });
    });

    describe(`${DATABASE_COUNT} databases of ${TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_DEFAULT} tables`, () => {
        const catalog = scaleCatalog(TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_DEFAULT);

        it('cannot fit the default quota, as the exact table ARNs alone outgrow what a role can hold', () => {
            expect(worstCaseGlueDemandOf(catalog)).toBeGreaterThan(roleCapacityOf(DEFAULT_MANAGED_POLICY_QUOTA));
        });

        it(
            'fails at the default quota naming managedPolicyQuota',
            () => {
                expect(overflowWith(catalog)).toContain('managedPolicyQuota');
            },
            SCALE_TIMEOUT_MS
        );

        it(
            'fails at an explicit quota of 10 with the same message as the default',
            () => {
                expect(overflowWith(catalog, DEFAULT_MANAGED_POLICY_QUOTA)).toEqual(overflowWith(catalog));
            },
            SCALE_TIMEOUT_MS
        );

        describe('at the maximum quota', () => {
            let resources: CrawlioResources;

            beforeAll(() => {
                resources = resourcesWith(catalog, MAXIMUM_MANAGED_POLICY_QUOTA);
            }, SCALE_TIMEOUT_MS);

            it('keeps every policy within the size limits and every role within the quota', () => {
                expect(new PolicyLimits(resources, MAXIMUM_MANAGED_POLICY_QUOTA).violations).toEqual([]);
            });

            it('uses more managed policies than the default quota allows', () => {
                expect(new PolicyLimits(resources, MAXIMUM_MANAGED_POLICY_QUOTA).largestManagedPolicyCount).toBeGreaterThan(DEFAULT_MANAGED_POLICY_QUOTA);
            });

            it('grants no Glue wildcard resource', () => {
                expectNoWildcardGlueAllow(resources);
            });

            it('still grants the last table of the last database to the ingest role', () => {
                const lastDatabase = catalog[catalog.length - 1];
                const lastTable = lastDatabase.tables?.[TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_DEFAULT - 1] ?? '';

                const ingest = GlueAllowances.ofRole(resources.permissionsOfFunction(INGEST_HANDLER));

                expect(ingest.isAllowedOn(glueTableArn(lastDatabase.name, lastTable))).toBe(true);
            });
        });
    });

    describe(`${DATABASE_COUNT} databases of ${TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_MAXIMUM} tables`, () => {
        const catalog = scaleCatalog(TABLES_PER_DATABASE_NEEDING_MORE_THAN_THE_MAXIMUM);

        it('cannot fit even the maximum quota, as the exact table ARNs alone outgrow what a role can hold', () => {
            expect(worstCaseGlueDemandOf(catalog)).toBeGreaterThan(roleCapacityOf(MAXIMUM_MANAGED_POLICY_QUOTA));
        });

        it(
            'fails at the maximum quota with the overflow error',
            () => {
                const message = overflowWith(catalog, MAXIMUM_MANAGED_POLICY_QUOTA);

                expect(message).toContain('managedPolicyQuota');
                expect(message).toMatch(/split/i);
            },
            SCALE_TIMEOUT_MS
        );
    });

    describe.each(BOUNDARIES)('the largest catalog of one database that fits %s', (_label, boundary) => {
        let largest = 0;
        let fitting: CrawlioResources;
        let overflow = '';

        beforeAll(() => {
            largest = boundary.largestFittingTableCount();
            fitting = boundary.fittedAt(largest);
            overflow = boundary.overflowAt(largest + 1);
        }, SCALE_TIMEOUT_MS);

        it('holds at least a quarter of what a role could hold', () => {
            expect(largest).toBeGreaterThanOrEqual(boundary.minimumExpectedTableCount);
        });

        it('keeps every policy within the size limits and every role within the quota', () => {
            expect(new PolicyLimits(fitting, boundary.managedPolicyQuota).violations).toEqual([]);
        });

        it('grants no Glue wildcard resource', () => {
            expectNoWildcardGlueAllow(fitting);
        });

        it('grants the first and the last table to the ingest role and nothing beyond the last', () => {
            const tables = tableNamesOf(largest + 1);
            const ingest = GlueAllowances.ofRole(fitting.permissionsOfFunction(INGEST_HANDLER));

            expect(ingest.isAllowedOn(glueTableArn(BOUNDARY_DATABASE, tables[0]))).toBe(true);
            expect(ingest.isAllowedOn(glueTableArn(BOUNDARY_DATABASE, tables[largest - 1]))).toBe(true);
            expect(GlueAllowances.inTemplate(fitting).isAllowedOn(glueTableArn(BOUNDARY_DATABASE, tables[largest]))).toBe(false);
        });

        it('fails with the overflow error naming managedPolicyQuota when one more table is listed', () => {
            expect(overflow).toContain('managedPolicyQuota');
        });

        it.each(OVERFLOW_GUIDANCE)('explains the overflow by naming %s', (_guidance, pattern) => {
            expect(overflow).toMatch(pattern);
        });
    });
});
