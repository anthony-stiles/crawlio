import { asObject, asText, canonicalForm, isJsonObject, JsonObject, JsonValue, listOf, sortedUnique } from './TemplateJson';

export class PolicyStatement {
    readonly effect: string;
    readonly actions: readonly string[];
    readonly resources: readonly string[];
    readonly principalServices: readonly string[];
    private readonly conditions: JsonObject;

    constructor(statement: JsonObject) {
        const principal = statement.Principal;

        this.effect = asText(statement.Effect);
        this.actions = listOf(statement.Action).map(asText);
        this.resources = listOf(statement.Resource).map(canonicalForm);
        this.principalServices = isJsonObject(principal) ? listOf(principal.Service).map(asText) : [];
        this.conditions = isJsonObject(statement.Condition) ? statement.Condition : {};
    }

    grants(action: string): boolean {
        return this.actions.some((pattern) => new RegExp(`^${pattern.replace(/\*/g, '.*')}$`, 'i').test(action));
    }

    belongsToService(service: string): boolean {
        return this.actions.some((action) => action.toLowerCase().startsWith(`${service}:`));
    }

    conditionValues(operator: string, key: string): string[] {
        const values = asObject(this.conditions[operator] ?? {})[key];

        return listOf(values).map(canonicalForm);
    }

    conditionValuesUnderAnyOperator(key: string): string[] {
        return Object.keys(this.conditions).flatMap((operator) => this.conditionValues(operator, key));
    }

    get conditionsByOperator(): Record<string, Record<string, string[]>> {
        return Object.fromEntries(
            Object.entries(this.conditions).map(([operator, keyed]) => [
                operator,
                Object.fromEntries(Object.keys(asObject(keyed)).map((key) => [key, this.conditionValues(operator, key)]))
            ])
        );
    }
}

export class PolicyStatements {
    readonly all: readonly PolicyStatement[];

    constructor(statements: readonly PolicyStatement[] = []) {
        this.all = statements;
    }

    static collectFrom(...documents: readonly JsonValue[]): PolicyStatements {
        return new PolicyStatements(documents.flatMap(findStatements));
    }

    get size(): number {
        return this.all.length;
    }

    get allowed(): PolicyStatements {
        return this.where((statement) => statement.effect === 'Allow');
    }

    get denied(): PolicyStatements {
        return this.where((statement) => statement.effect === 'Deny');
    }

    get actions(): string[] {
        return sortedUnique(this.all.flatMap((statement) => statement.actions));
    }

    get resources(): string[] {
        return sortedUnique(this.all.flatMap((statement) => statement.resources));
    }

    get resourcesByAction(): Record<string, string[]> {
        const collected = new Map<string, string[]>();
        for (const statement of this.all) {
            for (const action of statement.actions) {
                collected.set(action, [...(collected.get(action) ?? []), ...statement.resources]);
            }
        }

        return Object.fromEntries([...collected].map(([action, resources]) => [action, sortedUnique(resources)]));
    }

    conditionValuesByResource(operator: string, key: string): Record<string, string[]> {
        const collected = new Map<string, string[]>();
        for (const statement of this.all) {
            for (const resource of statement.resources) {
                collected.set(resource, [...(collected.get(resource) ?? []), ...statement.conditionValues(operator, key)]);
            }
        }

        return Object.fromEntries([...collected].map(([resource, values]) => [resource, sortedUnique(values)]));
    }

    granting(action: string): PolicyStatements {
        return this.where((statement) => statement.grants(action));
    }

    servicing(service: string): PolicyStatements {
        return this.where((statement) => statement.belongsToService(service));
    }

    where(predicate: (statement: PolicyStatement) => boolean): PolicyStatements {
        return new PolicyStatements(this.all.filter(predicate));
    }
}

function findStatements(value: JsonValue): PolicyStatement[] {
    if (Array.isArray(value)) {
        return value.flatMap(findStatements);
    }
    if (!isJsonObject(value)) {
        return [];
    }

    return Object.entries(value).flatMap(([key, child]) =>
        key === 'Statement' ? listOf(child).map((statement) => new PolicyStatement(asObject(statement))) : findStatements(child)
    );
}
