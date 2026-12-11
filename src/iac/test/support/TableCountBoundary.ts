import { createFixture } from './CrawlioFixture';
import { CrawlioResources } from './CrawlioResources';
import { tableNamesOf } from './GlueCatalogs';
import { DEFAULT_MANAGED_POLICY_QUOTA, MANAGED_POLICY_SIZE_LIMIT, roleCapacityOf, worstCaseTableEntrySize } from './PolicyLimits';

export const BOUNDARY_DATABASE = 'example_boundary';
const QUOTA_PROP = 'managedPolicyQuota';
const BISECTION_DIVISOR = 2;
const SMALLEST_CATALOG_TABLE_COUNT = 1;
const SHARE_OF_CAPACITY_THAT_MUST_FIT = 0.25;

type Synthesis = { readonly resources: CrawlioResources } | { readonly overflow: string };

export class TableCountBoundary {
    private constructor(
        readonly managedPolicyQuota: number,
        private readonly quotaIsExplicit: boolean
    ) {}

    static withQuota(managedPolicyQuota: number): TableCountBoundary {
        return new TableCountBoundary(managedPolicyQuota, true);
    }

    static withDefaultQuota(): TableCountBoundary {
        return new TableCountBoundary(DEFAULT_MANAGED_POLICY_QUOTA, false);
    }

    fittedAt(tableCount: number): CrawlioResources {
        const synthesis = this.synthesize(tableCount);
        if ('resources' in synthesis) {
            return synthesis.resources;
        }

        throw new Error(`${tableCount} tables did not fit: ${synthesis.overflow}`);
    }

    overflowAt(tableCount: number): string {
        const synthesis = this.synthesize(tableCount);
        if ('overflow' in synthesis) {
            return synthesis.overflow;
        }

        throw new Error(`${tableCount} tables fit but were expected to overflow`);
    }

    get minimumExpectedTableCount(): number {
        return Math.floor((SHARE_OF_CAPACITY_THAT_MUST_FIT * roleCapacityOf(this.managedPolicyQuota)) / this.tableEntrySize);
    }

    largestFittingTableCount(): number {
        let fitting = SMALLEST_CATALOG_TABLE_COUNT;
        let failing = this.tableCountThatCannotFit;
        this.overflowAt(failing);
        while (failing - fitting > 1) {
            const middle = Math.floor((fitting + failing) / BISECTION_DIVISOR);
            if ('resources' in this.synthesize(middle)) {
                fitting = middle;
            } else {
                failing = middle;
            }
        }

        return fitting;
    }

    private get tableCountThatCannotFit(): number {
        const capacityEvenWithoutAnAwsManagedPolicy = roleCapacityOf(this.managedPolicyQuota) + MANAGED_POLICY_SIZE_LIMIT;

        return Math.ceil(capacityEvenWithoutAnAwsManagedPolicy / this.tableEntrySize) + 1;
    }

    private get tableEntrySize(): number {
        return worstCaseTableEntrySize(BOUNDARY_DATABASE, tableNamesOf(1)[0]);
    }

    private synthesize(tableCount: number): Synthesis {
        try {
            const { resources } = createFixture({
                catalog: { databases: [{ name: BOUNDARY_DATABASE, tables: tableNamesOf(tableCount) }]},
                ...(this.quotaIsExplicit ? { managedPolicyQuota: this.managedPolicyQuota } : {})
            });

            return { resources };
        } catch (error) {
            const message = error instanceof Error ? error.message : String(error);
            if (!message.includes(QUOTA_PROP)) {
                throw error;
            }

            return { overflow: message };
        }
    }
}
