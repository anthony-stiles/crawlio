import { Stack } from 'aws-cdk-lib';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState } from '../lib';
import { ARCHIVE_PREFIX, GLUE_DENIED_ACTIONS, RUNTIME_ENVIRONMENT_VARIABLES, STATE_RECORD_ACTIONS } from './support/CrawlioContract';
import { ARCHIVE_BUCKET_NAME, createFixture, createFixtureWithState, CrawlioFixture } from './support/CrawlioFixture';
import { APPLY_PARTITION_HANDLER, INGEST_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, SUMMARIZE_RUN_HANDLER } from './support/CrawlioFunctions';
import { RolePermissions } from './support/RolePermissions';
import { asNumber, sortedUnique } from './support/TemplateJson';

const FIVE_HANDLERS = [INGEST_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, APPLY_PARTITION_HANDLER, SUMMARIZE_RUN_HANDLER].sort();
const RESULTS_FOLDER = 'reconcile/results';
const CUSTOM_ARCHIVE_PREFIX = 'lake-archive/crawlio/';

function summaryPermissionsOf(fixture: CrawlioFixture): RolePermissions {
    return fixture.resources.permissionsOfFunction(SUMMARIZE_RUN_HANDLER);
}

function resultsObjectsOf(fixture: CrawlioFixture, prefix: string = ARCHIVE_PREFIX): string {
    return fixture.canonical(fixture.archiveBucket.arnForObjects(`${prefix}${RESULTS_FOLDER}/*`));
}

describe('Reconcile summarize function', () => {
    describe('as a fifth function', () => {
        it('is added next to the four existing handlers', () => {
            const { resources } = createFixture();

            const handlers = resources
                .ofType('AWS::Lambda::Function')
                .map(({ properties }) => properties.Handler)
                .filter((handler) => typeof handler === 'string' && handler.startsWith('crawlio.'));

            expect(handlers).toHaveLength(5);
            expect(sortedUnique(handlers.map(String))).toEqual(FIVE_HANDLERS);
        });

        it('runs on Python 3.14 for arm64', () => {
            const { resources } = createFixture();

            expect(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER).properties).toMatchObject({
                Runtime: 'python3.14',
                Architectures: ['arm64']
            });
        });

        it('gets 1024 MB by default', () => {
            const { resources } = createFixture();

            expect(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER).properties).toMatchObject({ MemorySize: 1024 });
        });

        it('gets the requested memory size', () => {
            const { resources } = createFixture({ memorySize: 2048 });

            expect(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER).properties).toMatchObject({ MemorySize: 2048 });
        });

        it('stops before the 15 minute Lambda limit', () => {
            const { resources } = createFixture();

            const timeout = asNumber(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER).properties.Timeout);

            expect(timeout).toBeGreaterThan(0);
            expect(timeout).toBeLessThanOrEqual(900);
        });

        it('does not reserve concurrency', () => {
            const { resources } = createFixture();

            expect(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER).properties).not.toHaveProperty('ReservedConcurrentExecutions');
        });

        it('logs to a log group kept for one month', () => {
            const { resources } = createFixture();

            const logGroup = resources.logGroupOf(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER));

            expect(logGroup.type).toBe('AWS::Logs::LogGroup');
            expect(logGroup.properties).toMatchObject({ RetentionInDays: 30 });
        });

        it('has its own log group and its own role', () => {
            const { resources } = createFixture();
            const others = FIVE_HANDLERS.filter((handler) => handler !== SUMMARIZE_RUN_HANDLER).map((handler) => resources.functionHandledBy(handler));
            const summarize = resources.functionHandledBy(SUMMARIZE_RUN_HANDLER);

            expect(others.map((lambda) => resources.logGroupOf(lambda).logicalId)).not.toContain(resources.logGroupOf(summarize).logicalId);
            expect(others.map((lambda) => resources.roleOf(lambda).logicalId)).not.toContain(resources.roleOf(summarize).logicalId);
        });
    });

    describe('environment', () => {
        it('has exactly the runtime variables', () => {
            const { resources } = createFixture();

            const variables = Object.keys(resources.environmentOf(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER)));

            expect(variables.sort()).toEqual(RUNTIME_ENVIRONMENT_VARIABLES);
        });

        it('has the same values as the ingest function', () => {
            const { resources } = createFixture({ dryRun: true, logLevel: 'DEBUG' });

            const summarizeEnvironment = resources.environmentOf(resources.functionHandledBy(SUMMARIZE_RUN_HANDLER));

            expect(summarizeEnvironment).toEqual(resources.environmentOf(resources.functionHandledBy(INGEST_HANDLER)));
        });
    });

    describe('permissions', () => {
        it('reads the reconcile results and nothing else in S3', () => {
            const fixture = createFixture();

            const s3Grants = summaryPermissionsOf(fixture).allowed.servicing('s3');

            expect(s3Grants.actions).toEqual(['s3:GetObject']);
            expect(s3Grants.resources).toEqual([resultsObjectsOf(fixture)]);
        });

        it('reads the results under a custom archive prefix', () => {
            const fixture = createFixtureWithState(
                (stack: Stack) =>
                    new CrawlioState(stack, 'State', {
                        archiveBucket: Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME),
                        archivePrefix: CUSTOM_ARCHIVE_PREFIX
                    })
            );

            const s3Grants = summaryPermissionsOf(fixture).allowed.servicing('s3');

            expect(s3Grants.resources).toEqual([resultsObjectsOf(fixture, CUSTOM_ARCHIVE_PREFIX)]);
        });

        it('writes run records to the state table', () => {
            const fixture = createFixture();
            const stateTableArn = fixture.canonical(fixture.state.stateTable.tableArn);

            const writes = summaryPermissionsOf(fixture).allowed.where((statement) => STATE_RECORD_ACTIONS.some((action) => statement.grants(action)));

            expect(writes.size).toBeGreaterThan(0);
            expect(writes.resources).toContain(stateTableArn);
        });

        it('does not touch the objects table', () => {
            const fixture = createFixture();
            const objectsTableArn = fixture.canonical(fixture.state.objectsTable.tableArn);

            const dynamoGrants = summaryPermissionsOf(fixture).allowed.servicing('dynamodb');

            expect(dynamoGrants.resources).not.toContain(objectsTableArn);
        });

        it('allows no Glue action', () => {
            const fixture = createFixture();

            expect(summaryPermissionsOf(fixture).allowed.servicing('glue').size).toBe(0);
        });

        it('allows no queue, workflow, event or notification action', () => {
            const fixture = createFixture();

            const granted = summaryPermissionsOf(fixture).allowed;

            expect(['sqs', 'states', 'events', 'sns'].flatMap((service) => granted.servicing(service).actions)).toEqual([]);
        });

        it('allows no wildcard action', () => {
            const fixture = createFixture();

            const wildcards = summaryPermissionsOf(fixture).allowed.actions.filter((action) => action.includes('*'));

            expect(wildcards).toEqual([]);
        });

        it('denies at most the Glue deletions', () => {
            const fixture = createFixture();

            const denied = summaryPermissionsOf(fixture).denied;

            expect(denied.actions.filter((action) => !GLUE_DENIED_ACTIONS.includes(action))).toEqual([]);
        });
    });
});
