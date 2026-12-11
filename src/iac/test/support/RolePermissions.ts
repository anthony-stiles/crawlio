import { OVERFLOW_POLICY_MARKER } from './CrawlioContract';
import { PolicyStatements } from './PolicyStatements';
import { TemplateResource } from './TemplateResource';
import { asObject, canonicalForm, JsonValue, listOf } from './TemplateJson';

const MANAGED_POLICY_TYPE = 'AWS::IAM::ManagedPolicy';
const POLICY_TYPE = 'AWS::IAM::Policy';

export class RolePermissions {
    readonly role: TemplateResource;
    private readonly attachedPolicies: readonly TemplateResource[];

    constructor(role: TemplateResource, attachedPolicies: readonly TemplateResource[]) {
        this.role = role;
        this.attachedPolicies = attachedPolicies;
    }

    get statements(): PolicyStatements {
        return PolicyStatements.collectFrom(...this.policyDocuments, ...this.managedPolicyDocuments);
    }

    get allowed(): PolicyStatements {
        return this.statements.allowed;
    }

    get denied(): PolicyStatements {
        return this.statements.denied;
    }

    get managedPolicyArns(): string[] {
        return listOf(this.role.properties.ManagedPolicyArns).map(canonicalForm).sort();
    }

    get defaultPolicies(): TemplateResource[] {
        return this.attachedPolicies.filter((policy) => policy.type === POLICY_TYPE);
    }

    get managedPolicies(): TemplateResource[] {
        return this.attachedPolicies.filter((policy) => policy.type === MANAGED_POLICY_TYPE);
    }

    get overflowPolicies(): TemplateResource[] {
        return this.managedPolicies.filter((policy) => policy.logicalId.includes(OVERFLOW_POLICY_MARKER));
    }

    get nonOverflowManagedPolicies(): TemplateResource[] {
        return this.managedPolicies.filter((policy) => !policy.logicalId.includes(OVERFLOW_POLICY_MARKER));
    }

    get policyDocuments(): JsonValue[] {
        const defaultPolicyDocuments = this.defaultPolicies.map((policy) => policy.properties.PolicyDocument);
        const inlineDocuments = listOf(this.role.properties.Policies).map((policy) => asObject(policy).PolicyDocument);

        return [...defaultPolicyDocuments, ...inlineDocuments];
    }

    get managedPolicyDocuments(): JsonValue[] {
        return this.managedPolicies.map((policy) => policy.properties.PolicyDocument);
    }

    get managedPolicyCount(): number {
        const attachedManagedPolicyReferences = this.managedPolicies.map((policy) => `{{Ref:${policy.logicalId}}}`);

        return new Set([...this.managedPolicyArns, ...attachedManagedPolicyReferences]).size;
    }
}
