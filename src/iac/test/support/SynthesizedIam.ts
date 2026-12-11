import { CrawlioResources } from './CrawlioResources';
import { PolicyStatement, PolicyStatements } from './PolicyStatements';
import { TemplateResource } from './TemplateResource';

export interface SynthesizedPrincipal {
    readonly name: string;
    readonly allowedActions: string[];
    readonly deniedActions: string[];
}

const CRAWLIO_HANDLER_PREFIX = 'crawlio.handlers.';
const STATE_MACHINE_NAMES = ['ReconcileAll', 'ReconcileTable'];
const LOGICAL_ID_HASH = /[0-9A-F]{8}$/;
const STATE_MACHINE_TYPE = 'AWS::StepFunctions::StateMachine';
const LAMBDA_FUNCTION_TYPE = 'AWS::Lambda::Function';

export class SynthesizedIam {
    constructor(private readonly resources: CrawlioResources) {}

    get crawlioFunctions(): SynthesizedPrincipal[] {
        return this.resources
            .ofType(LAMBDA_FUNCTION_TYPE)
            .filter(({ properties }) => String(properties.Handler).startsWith(CRAWLIO_HANDLER_PREFIX))
            .map((lambda) => this.principalOf(String(lambda.properties.Handler), lambda));
    }

    get stateMachines(): SynthesizedPrincipal[] {
        return this.resources.ofType(STATE_MACHINE_TYPE).map((stateMachine) => this.principalOf(this.stateMachineName(stateMachine), stateMachine));
    }

    get allowStatements(): PolicyStatements {
        return this.resources.allStatements().allowed;
    }

    ingestQueueAllowsGranting(action: string): readonly PolicyStatement[] {
        return this.resources.queuePolicyStatements(this.resources.ingestQueue()).allowed.granting(action).all;
    }

    describeIngestQueueAllowsLackingConditions(action: string, conditions: readonly string[]): string[] {
        return this.ingestQueueAllowsGranting(action).flatMap((statement) =>
            conditions
                .filter((condition) => !this.carries(statement, condition))
                .map((condition) => `Allow of ${action} to [${statement.principalServices.join(', ')}] lacks ${condition}`)
        );
    }

    private carries(statement: PolicyStatement, condition: string): boolean {
        const separator = condition.indexOf(':');

        return statement.conditionValues(condition.slice(0, separator), condition.slice(separator + 1)).length > 0;
    }

    private principalOf(name: string, resource: TemplateResource): SynthesizedPrincipal {
        const permissions = this.resources.permissionsOf(this.resources.roleOf(resource));

        return { name, allowedActions: permissions.allowed.actions, deniedActions: permissions.denied.actions };
    }

    private stateMachineName({ logicalId }: TemplateResource): string {
        const unhashedId = logicalId.replace(LOGICAL_ID_HASH, '');

        return STATE_MACHINE_NAMES.find((name) => unhashedId.endsWith(name)) ?? unhashedId;
    }
}
