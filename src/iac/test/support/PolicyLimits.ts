import { App, ArnFormat, Stack } from 'aws-cdk-lib';
import { CrawlioCatalogDatabase } from '../../lib';
import { CrawlioResources } from './CrawlioResources';
import { worstCaseSizeOf } from './PolicyDocumentSize';
import { RolePermissions } from './RolePermissions';

export const INLINE_POLICIES_SIZE_LIMIT = 10240;
export const MANAGED_POLICY_SIZE_LIMIT = 6144;
export const DEFAULT_MANAGED_POLICY_QUOTA = 10;

const SIZE_PROBE = new Stack(new App(), 'SizeProbe');
const COMMA_AFTER_ENTRY = 1;

export function roleCapacityOf(managedPolicyQuota: number): number {
    return INLINE_POLICIES_SIZE_LIMIT + (managedPolicyQuota - 1) * MANAGED_POLICY_SIZE_LIMIT;
}

function worstCaseGlueEntrySize(resource: string, resourceName: string): number {
    const arn = SIZE_PROBE.formatArn({ service: 'glue', resource, resourceName, arnFormat: ArnFormat.SLASH_RESOURCE_NAME });

    return worstCaseSizeOf(SIZE_PROBE.resolve(arn)) + COMMA_AFTER_ENTRY;
}

export function worstCaseTableEntrySize(database: string, table: string): number {
    return worstCaseGlueEntrySize('table', `${database}/${table}`);
}

export function worstCaseGlueDemandOf(databases: readonly CrawlioCatalogDatabase[]): number {
    return databases
        .map(({ name, tables = [], exclusive = false }) => {
            const scopedTables = exclusive ? ['*'] : tables;
            const tableEntries = scopedTables.map((table) => worstCaseTableEntrySize(name, table));

            return [worstCaseGlueEntrySize('database', name), ...tableEntries].reduce((total, size) => total + size, 0);
        })
        .reduce((total, size) => total + size, 0);
}

export class PolicyLimits {
    private readonly roles: readonly RolePermissions[];

    constructor(
        resources: CrawlioResources,
        private readonly managedPolicyQuota: number = DEFAULT_MANAGED_POLICY_QUOTA
    ) {
        this.roles = resources.ofType('AWS::IAM::Role').map((role) => resources.permissionsOf(role));
    }

    get violations(): string[] {
        return [...this.oversizedManagedPolicies, ...this.oversizedInlinePolicies, ...this.overloadedRoles];
    }

    get largestManagedPolicyCount(): number {
        return Math.max(...this.roles.map((permissions) => permissions.managedPolicyCount));
    }

    private get oversizedManagedPolicies(): string[] {
        return this.roles.flatMap(({ role, managedPolicies }) =>
            managedPolicies
                .map((policy) => ({ policy: policy.logicalId, size: worstCaseSizeOf(policy.properties.PolicyDocument) }))
                .filter(({ size }) => size > MANAGED_POLICY_SIZE_LIMIT)
                .map(({ policy, size }) => `managed policy ${policy} of role ${role.logicalId} is ${size} characters`)
        );
    }

    private get oversizedInlinePolicies(): string[] {
        return this.roles
            .map(({ role, policyDocuments }) => ({
                role: role.logicalId,
                size: policyDocuments.map((document) => worstCaseSizeOf(document)).reduce((total, size) => total + size, 0)
            }))
            .filter(({ size }) => size > INLINE_POLICIES_SIZE_LIMIT)
            .map(({ role, size }) => `inline policies of role ${role} total ${size} characters`);
    }

    private get overloadedRoles(): string[] {
        return this.roles
            .filter(({ managedPolicyCount }) => managedPolicyCount > this.managedPolicyQuota)
            .map(({ role, managedPolicyCount }) => `role ${role.logicalId} has ${managedPolicyCount} managed policies, over the quota of ${this.managedPolicyQuota}`);
    }
}
