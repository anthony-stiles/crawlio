import { Template } from 'aws-cdk-lib/assertions';
import { PolicyStatements } from './PolicyStatements';
import { RolePermissions } from './RolePermissions';
import { StateMachineDefinition } from './StateMachineDefinition';
import { TemplateResource } from './TemplateResource';
import {
    asObject,
    asText,
    canonicalForm,
    isJsonObject,
    isReference,
    JsonObject,
    JsonValue,
    listOf,
    logicalIdOf
} from './TemplateJson';

export class CrawlioResources {
    private readonly declared: JsonObject;

    constructor(template: Template) {
        this.declared = asObject(template.toJSON().Resources);
    }

    ofType(type: string): TemplateResource[] {
        return Object.keys(this.declared)
            .map((logicalId) => this.resourceNamed(logicalId))
            .filter((resource) => resource.type === type);
    }

    referencedBy(reference: JsonValue | undefined): TemplateResource {
        return this.resourceNamed(logicalIdOf(reference));
    }

    arnOf(resource: TemplateResource): JsonObject {
        return { 'Fn::GetAtt': [resource.logicalId, 'Arn']};
    }

    functionHandledBy(handler: string): TemplateResource {
        const candidates = this.ofType('AWS::Lambda::Function').filter((lambda) => lambda.properties.Handler === handler);

        return this.exactlyOne(candidates, `function with handler ${handler}`);
    }

    environmentOf(lambda: TemplateResource): JsonObject {
        return asObject(asObject(lambda.properties.Environment).Variables);
    }

    notificationRulesOf(notifications: TemplateResource): string[] {
        const configuration = asObject(notifications.properties.NotificationConfiguration);

        return listOf(configuration.QueueConfigurations)
            .map(asObject)
            .map((rule) => {
                const [filterRule] = listOf(asObject(asObject(rule.Filter).Key).FilterRules).map(asObject);

                return [
                    listOf(rule.Events).map(asText).join(','),
                    `${asText(filterRule.Name)}=${asText(filterRule.Value)}`,
                    canonicalForm(rule.QueueArn)
                ].join(' ');
            })
            .sort();
    }

    logGroupOf(lambda: TemplateResource): TemplateResource {
        return this.referencedBy(asObject(lambda.properties.LoggingConfig).LogGroup);
    }

    ingestQueue(): TemplateResource {
        const candidates = this.ofType('AWS::SQS::Queue').filter((queue) => 'RedrivePolicy' in queue.properties);

        return this.exactlyOne(candidates, 'queue with a redrive policy');
    }

    deadLetterQueue(): TemplateResource {
        return this.referencedBy(asObject(this.ingestQueue().properties.RedrivePolicy).deadLetterTargetArn);
    }

    roleOf(resource: TemplateResource): TemplateResource {
        return this.referencedBy(resource.properties.Role ?? resource.properties.RoleArn);
    }

    permissionsOf(role: TemplateResource): RolePermissions {
        const attachedByRoles = [...this.ofType('AWS::IAM::Policy'), ...this.ofType('AWS::IAM::ManagedPolicy')].filter((policy) =>
            listOf(policy.properties.Roles).some((reference) => logicalIdOf(reference) === role.logicalId)
        );
        const attachedByArn = listOf(role.properties.ManagedPolicyArns)
            .filter(isReference)
            .map((reference) => this.referencedBy(reference))
            .filter((policy) => policy.type === 'AWS::IAM::ManagedPolicy');
        const uniquePolicies = new Map([...attachedByRoles, ...attachedByArn].map((policy) => [policy.logicalId, policy]));

        return new RolePermissions(role, [...uniquePolicies.values()]);
    }

    permissionsOfFunction(handler: string): RolePermissions {
        return this.permissionsOf(this.roleOf(this.functionHandledBy(handler)));
    }

    statementsOf(role: TemplateResource): PolicyStatements {
        return this.permissionsOf(role).statements;
    }

    queuePoliciesOf(queue: TemplateResource): TemplateResource[] {
        return this.ofType('AWS::SQS::QueuePolicy').filter((policy) =>
            listOf(policy.properties.Queues).some((reference) => logicalIdOf(reference) === queue.logicalId)
        );
    }

    queuePolicyStatements(queue: TemplateResource): PolicyStatements {
        return PolicyStatements.collectFrom(...this.queuePoliciesOf(queue).map((policy) => policy.properties.PolicyDocument));
    }

    dependenciesOf(resource: TemplateResource): string[] {
        return listOf(asObject(this.declared[resource.logicalId]).DependsOn).map(asText);
    }

    allStatements(): PolicyStatements {
        return PolicyStatements.collectFrom(this.declared);
    }

    definitionOf(stateMachine: TemplateResource): StateMachineDefinition {
        return StateMachineDefinition.parse(stateMachine.properties.DefinitionString);
    }

    only(type: string): TemplateResource {
        return this.exactlyOne(this.ofType(type), `resource of type ${type}`);
    }

    private resourceNamed(logicalId: string): TemplateResource {
        const resource = this.declared[logicalId];
        if (!isJsonObject(resource)) {
            throw new Error(`The template declares no resource named ${logicalId}`);
        }

        return {
            logicalId,
            type: asText(resource.Type),
            properties: isJsonObject(resource.Properties) ? resource.Properties : {}
        };
    }

    private exactlyOne(candidates: readonly TemplateResource[], description: string): TemplateResource {
        if (candidates.length !== 1) {
            throw new Error(`Expected exactly one ${description} but found ${candidates.length}`);
        }

        return candidates[0];
    }
}
