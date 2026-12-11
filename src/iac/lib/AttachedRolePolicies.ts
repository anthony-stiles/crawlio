import { Stack } from 'aws-cdk-lib';
import { CfnManagedPolicy, CfnPolicy, CfnRole } from 'aws-cdk-lib/aws-iam';

export interface AttachedPolicy {
    readonly path: string;
    readonly document: unknown;
}

export class AttachedRolePolicies {
    private readonly stack: Stack;
    private readonly roleReference: string;

    constructor(private readonly role: CfnRole) {
        this.stack = Stack.of(role);
        this.roleReference = this.serialized(role.ref);
    }

    get inline(): AttachedPolicy[] {
        return this.stack.node
            .findAll()
            .filter((construct): construct is CfnPolicy => construct instanceof CfnPolicy)
            .filter(({ roles }) => this.isThisRole(roles))
            .map((policy) => ({ path: this.pathOf(policy), document: policy.policyDocument }));
    }

    get managed(): AttachedPolicy[] {
        return this.attachedManagedPolicies().map((policy) => ({ path: this.pathOf(policy), document: policy.policyDocument }));
    }

    get managedPolicyCount(): number {
        const listedByRole = this.serializedEntries(this.role.managedPolicyArns);
        const attachingThemselves = this.attachedManagedPolicies().map(({ ref }) => this.serialized(ref));

        return new Set([...listedByRole, ...attachingThemselves]).size;
    }

    private attachedManagedPolicies(): CfnManagedPolicy[] {
        return this.stack.node
            .findAll()
            .filter((construct): construct is CfnManagedPolicy => construct instanceof CfnManagedPolicy)
            .filter(({ roles }) => this.isThisRole(roles));
    }

    private isThisRole(roles: readonly string[] | undefined): boolean {
        return this.serializedEntries(roles).includes(this.roleReference);
    }

    private pathOf(policy: CfnPolicy | CfnManagedPolicy): string {
        return policy.node.scope?.node.path ?? policy.node.path;
    }

    private serializedEntries(list: unknown): string[] {
        const resolved: unknown = this.stack.resolve(list);

        return Array.isArray(resolved) ? resolved.map((entry) => this.serialized(entry)) : [];
    }

    private serialized(value: unknown): string {
        return JSON.stringify(this.stack.resolve(value));
    }
}
