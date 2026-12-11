import { Stack } from 'aws-cdk-lib';
import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { WorstCaseSubstitution } from './WorstCaseSubstitution';

const ENTRY_SEPARATOR_SIZE = 1;
const RESOURCE_PROPERTY_SIZE = ',"Resource":[]'.length;

export const EMPTY_POLICY_DOCUMENT_SIZE = JSON.stringify({ Statement: [], Version: '2012-10-17' }).length;

export class WorstCasePolicySize {
    private readonly substitution = new WorstCaseSubstitution();

    constructor(private readonly stack: Stack) {}

    ofDocument(document: unknown): number {
        return this.serializedSizeOf(document);
    }

    ofStatement(statement: PolicyStatement): number {
        const resourcesSize = statement.resources.reduce((total, arn) => total + this.ofResource(arn), 0);

        return this.ofStatementWithoutResources(statement) + resourcesSize;
    }

    ofStatementWithoutResources(statement: PolicyStatement): number {
        const { Resource: _resources, ...withoutResources }: Record<string, unknown> = statement.toStatementJson();

        return this.serializedSizeOf(withoutResources) + RESOURCE_PROPERTY_SIZE + ENTRY_SEPARATOR_SIZE;
    }

    ofResource(resource: string): number {
        return this.serializedSizeOf(resource) + ENTRY_SEPARATOR_SIZE;
    }

    private serializedSizeOf(value: unknown): number {
        return JSON.stringify(this.substitution.of(this.stack.resolve(value))).length;
    }
}
