import { CrawlioResources } from './CrawlioResources';
import { RolePermissions } from './RolePermissions';
import { TemplateResource } from './TemplateResource';

export interface RuntimeRole {
    readonly name: string;
    readonly permissions: RolePermissions;
}

const CRAWLIO_HANDLER_PREFIX = 'crawlio.handlers.';
const LAMBDA_FUNCTION_TYPE = 'AWS::Lambda::Function';
const STATE_MACHINE_TYPE = 'AWS::StepFunctions::StateMachine';
const ROLE_TYPE = 'AWS::IAM::Role';

export class RuntimeRoles {
    constructor(private readonly resources: CrawlioResources) {}

    get functions(): RuntimeRole[] {
        return this.resources
            .ofType(LAMBDA_FUNCTION_TYPE)
            .filter(({ properties }) => String(properties.Handler).startsWith(CRAWLIO_HANDLER_PREFIX))
            .map((lambda) => this.roleOf(String(lambda.properties.Handler), lambda));
    }

    get stateMachines(): RuntimeRole[] {
        return this.resources.ofType(STATE_MACHINE_TYPE).map((machine) => this.roleOf(machine.logicalId, machine));
    }

    get everyRole(): RuntimeRole[] {
        return this.resources
            .ofType(ROLE_TYPE)
            .map((role) => ({ name: role.logicalId, permissions: this.resources.permissionsOf(role) }));
    }

    get runtimeRoles(): RuntimeRole[] {
        return [...this.functions, ...this.stateMachines];
    }

    functionHandledBy(handler: string): RuntimeRole {
        return { name: handler, permissions: this.resources.permissionsOfFunction(handler) };
    }

    namesAllowing(action: string): string[] {
        return this.everyRole.filter(({ permissions }) => permissions.allowed.granting(action).size > 0).map(({ name }) => name);
    }

    runtimeRoleNamesAllowing(action: string): string[] {
        return this.runtimeRoles.filter(({ permissions }) => permissions.allowed.granting(action).size > 0).map(({ name }) => name);
    }

    private roleOf(name: string, resource: TemplateResource): RuntimeRole {
        return { name, permissions: this.resources.permissionsOf(this.resources.roleOf(resource)) };
    }
}
