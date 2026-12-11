import { PolicyStatements } from './PolicyStatements';

export interface StatementShape {
    readonly actions: string[];
    readonly resources: string[];
    readonly listedPrefixes: string[];
}

export function statementShapesOf(statements: PolicyStatements): StatementShape[] {
    return statements.all
        .map((statement) => ({
            actions: [...statement.actions].sort(),
            resources: [...statement.resources].sort(),
            listedPrefixes: [...statement.conditionValues('StringLike', 's3:prefix')].sort()
        }))
        .sort((left, right) => JSON.stringify(left).localeCompare(JSON.stringify(right)));
}

export function resourceCountsOf(statements: PolicyStatements): number[] {
    return statements.all.map((statement) => statement.resources.length).sort((left, right) => left - right);
}
