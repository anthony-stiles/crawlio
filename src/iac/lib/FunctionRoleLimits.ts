import { CfnRole, Role } from 'aws-cdk-lib/aws-iam';
import { IValidation } from 'constructs';
import { AttachedPolicy, AttachedRolePolicies } from './AttachedRolePolicies';
import { INLINE_POLICIES_SIZE_LIMIT, MANAGED_POLICY_SIZE_LIMIT } from './IamSizeLimits';
import { ManagedPolicyQuota } from './ManagedPolicyQuota';
import { WorstCasePolicySize } from './WorstCasePolicySize';

const KEEP_RESOURCES_EXACT = 'Never widen a wildcard to make a grant fit.';
const SPLIT_BY_DATABASE_GROUP = 'split the catalog into disjoint deployments by database group so that each role carries fewer Glue resources';

export class FunctionRoleLimits implements IValidation {
    constructor(
        private readonly functionName: string,
        private readonly role: Role,
        private readonly size: WorstCasePolicySize,
        private readonly quota: ManagedPolicyQuota
    ) {}

    validate(): string[] {
        const attached = new AttachedRolePolicies(this.role.node.defaultChild as CfnRole);

        return [
            ...this.inlineViolations(attached.inline),
            ...this.managedSizeViolations(attached.managed),
            ...this.managedCountViolations(attached.managedPolicyCount)
        ];
    }

    private inlineViolations(policies: readonly AttachedPolicy[]): string[] {
        const total = policies.reduce((sum, { document }) => sum + this.size.ofDocument(document), 0);
        if (total <= INLINE_POLICIES_SIZE_LIMIT) {
            return [];
        }

        return [
            `The role of the ${this.functionName} function has ${total} characters of inline policy at their worst case, ` +
                `over the IAM limit of ${INLINE_POLICIES_SIZE_LIMIT}: the grants added after construction do not fit next to the grants crawlio packed into the inline policy. ` +
                `Move the grant to another role or ${SPLIT_BY_DATABASE_GROUP}. ${KEEP_RESOURCES_EXACT}`
        ];
    }

    private managedSizeViolations(policies: readonly AttachedPolicy[]): string[] {
        return policies
            .map(({ path, document }) => ({ path, size: this.size.ofDocument(document) }))
            .filter(({ size }) => size > MANAGED_POLICY_SIZE_LIMIT)
            .map(
                ({ path, size }) =>
                    `The managed policy ${path} of the ${this.functionName} function has ${size} characters at its worst case, ` +
                    `over the IAM limit of ${MANAGED_POLICY_SIZE_LIMIT}: a statement is never divided across policies after construction. ` +
                    `Grant the resources in several smaller statements, move the grant to another role or ${SPLIT_BY_DATABASE_GROUP}. ${KEEP_RESOURCES_EXACT}`
            );
    }

    private managedCountViolations(count: number): string[] {
        if (count <= this.quota.value) {
            return [];
        }

        return [
            `The role of the ${this.functionName} function has ${count} managed policies attached once the grants added after construction are counted, ` +
                `over managedPolicyQuota ${this.quota.value}. Move the grant to another role. ${this.quota.overflowError(this.functionName).message} ${KEEP_RESOURCES_EXACT}`
        ];
    }
}
