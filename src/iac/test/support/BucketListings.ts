import { PolicyStatement, PolicyStatements } from './PolicyStatements';
import { sortedUnique } from './TemplateJson';

const LIST_BUCKET_ACTION = 's3:ListBucket';
const PREFIX_OPERATOR = 'StringLike';
const PREFIX_KEY = 's3:prefix';
const BARE_WILDCARD = '*';
const BUCKET_ARN = /^arn:.+:s3:::[^/*?]+$|^\{\{GetAtt:[^.]+\.Arn\}\}$/;

export function prefixesWithWildcardForms(prefixes: readonly string[]): string[] {
    return sortedUnique(prefixes.flatMap((prefix) => [prefix, `${prefix}*`]));
}

export class BucketListings {
    private readonly statements: PolicyStatements;

    private constructor(statements: PolicyStatements) {
        this.statements = statements;
    }

    static of(permitted: PolicyStatements): BucketListings {
        return new BucketListings(permitted.allowed.granting(LIST_BUCKET_ACTION));
    }

    get size(): number {
        return this.statements.size;
    }

    get buckets(): string[] {
        return this.statements.resources;
    }

    get prefixesByBucket(): Record<string, string[]> {
        return this.statements.conditionValuesByResource(PREFIX_OPERATOR, PREFIX_KEY);
    }

    get withoutPrefixCondition(): readonly PolicyStatement[] {
        return this.statements.where((statement) => this.prefixValuesOf(statement).length === 0).all;
    }

    get withBareWildcardPrefix(): readonly PolicyStatement[] {
        return this.statements.where((statement) => this.prefixValuesOf(statement).includes(BARE_WILDCARD)).all;
    }

    get notOnExactlyOneBucketArn(): readonly PolicyStatement[] {
        return this.statements.where(({ resources }) => resources.length !== 1 || !BUCKET_ARN.test(resources[0])).all;
    }

    get repeatedPrefixValues(): string[] {
        const occurrences = new Map<string, number>();
        for (const statement of this.statements.all) {
            for (const resource of statement.resources) {
                for (const value of this.prefixValuesOf(statement)) {
                    const key = `${resource} ${value}`;
                    occurrences.set(key, (occurrences.get(key) ?? 0) + 1);
                }
            }
        }

        return [...occurrences].filter(([, count]) => count > 1).map(([key]) => key);
    }

    private prefixValuesOf(statement: PolicyStatement): string[] {
        return statement.conditionValues(PREFIX_OPERATOR, PREFIX_KEY);
    }
}
