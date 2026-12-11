import { S3_SERVICE_PRINCIPAL } from './CrawlioContract';
import { CrawlioFixture } from './CrawlioFixture';
import { PolicyStatements } from './PolicyStatements';

export type ConditionsByOperator = Record<string, Record<string, string[]>>;

export function s3SendersOf(fixture: CrawlioFixture): PolicyStatements {
    return fixture.resources
        .queuePolicyStatements(fixture.resources.ingestQueue())
        .allowed.where((statement) => statement.principalServices.includes(S3_SERVICE_PRINCIPAL));
}

export function trustedSourceConditions(bucketArn: string, account: string): ConditionsByOperator {
    return {
        ArnEquals: { 'aws:SourceArn': [bucketArn]},
        StringEquals: { 'aws:SourceAccount': [account]}
    };
}

export function conditionsBySourceArn(senders: PolicyStatements): Record<string, ConditionsByOperator> {
    return Object.fromEntries(
        senders.all.map((statement) => [statement.conditionValuesUnderAnyOperator('aws:SourceArn').join(','), statement.conditionsByOperator])
    );
}

export function sourceArnsOf(senders: PolicyStatements): string[] {
    return senders.all.flatMap((statement) => statement.conditionValuesUnderAnyOperator('aws:SourceArn')).sort();
}
