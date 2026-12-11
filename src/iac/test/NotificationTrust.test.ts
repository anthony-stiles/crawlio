import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { Topic } from 'aws-cdk-lib/aws-sns';
import {
    IMPORTED_BUCKET_ACCOUNT,
    STACK_ENVIRONMENT,
    bucketImportedWithAccount,
    bucketWithDeployTimeAccount
} from './support/BucketOwners';
import { ACCOUNT_ID_REFERENCE, S3_NOTIFICATION_ACTIONS, S3_SERVICE_PRINCIPAL } from './support/CrawlioContract';
import {
    CrawlioFixture,
    LAKE_PREFIXES,
    LANDING_PREFIXES,
    createFixture,
    createFixtureInEnvironment
} from './support/CrawlioFixture';
import { conditionsBySourceArn, s3SendersOf, trustedSourceConditions } from './support/S3Senders';
import { canonicalForm, sortedUnique } from './support/TemplateJson';

const BUCKET_NOTIFICATIONS = 'Custom::S3BucketNotifications';
const SNS_SERVICE_PRINCIPAL = 'sns.amazonaws.com';

interface TrustScenario {
    readonly name: string;
    readonly createScenarioFixture: () => CrawlioFixture;
    readonly bucketIn: (fixture: CrawlioFixture) => IBucket;
    readonly owningAccount: string;
}

const TRUST_SCENARIOS: readonly TrustScenario[] = [
    {
        name: 'a bucket imported by name into an environment-agnostic stack',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => fixture.lakeBucket,
        owningAccount: ACCOUNT_ID_REFERENCE
    },
    {
        name: 'a bucket created in an environment-agnostic stack',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => new Bucket(fixture.stack, 'CreatedBucket'),
        owningAccount: ACCOUNT_ID_REFERENCE
    },
    {
        name: 'a bucket imported with an explicit account into an environment-agnostic stack',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        owningAccount: IMPORTED_BUCKET_ACCOUNT
    },
    {
        name: 'a bucket imported by name into a stack with an explicit environment',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: (fixture) => fixture.lakeBucket,
        owningAccount: STACK_ENVIRONMENT.account
    },
    {
        name: 'a bucket created in a stack with an explicit environment',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: (fixture) => new Bucket(fixture.stack, 'CreatedBucket'),
        owningAccount: STACK_ENVIRONMENT.account
    },
    {
        name: 'a bucket imported with an explicit account into a stack with another explicit account',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        owningAccount: IMPORTED_BUCKET_ACCOUNT
    },
    {
        name: 'a bucket whose account is known only at deploy time in an environment-agnostic stack',
        createScenarioFixture: () => createFixture(),
        bucketIn: bucketWithDeployTimeAccount,
        owningAccount: ACCOUNT_ID_REFERENCE
    },
    {
        name: 'a bucket whose account is known only at deploy time in a stack with an explicit environment',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: bucketWithDeployTimeAccount,
        owningAccount: STACK_ENVIRONMENT.account
    }
];

function createReceivingFixture(): CrawlioFixture {
    const fixture = createFixture();
    fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);

    return fixture;
}

function ingestQueueArnOf(fixture: CrawlioFixture): string {
    return canonicalForm(fixture.resources.arnOf(fixture.resources.ingestQueue()));
}

describe('Crawlio notification trust', () => {
    describe('the statement that lets S3 send to the ingest queue', () => {
        it('is the only statement for the S3 service principal', () => {
            const fixture = createReceivingFixture();

            const s3Senders = s3SendersOf(fixture);

            expect(s3Senders.size).toBe(1);
        });

        it('names the S3 service as its only principal', () => {
            const fixture = createReceivingFixture();

            const principals = s3SendersOf(fixture).all.map((statement) => statement.principalServices);

            expect(principals).toEqual([[S3_SERVICE_PRINCIPAL]]);
        });

        it('applies to the ingest queue alone', () => {
            const fixture = createReceivingFixture();

            const resources = s3SendersOf(fixture).all.map((statement) => statement.resources);

            expect(resources).toEqual([[ingestQueueArnOf(fixture)]]);
        });

        it('allows sending messages and nothing beyond what S3 needs for the queue', () => {
            const fixture = createReceivingFixture();

            const { actions } = s3SendersOf(fixture);

            expect(actions).toContain('sqs:SendMessage');
            expect(actions.filter((action) => !S3_NOTIFICATION_ACTIONS.includes(action))).toEqual([]);
        });

        it('is conditioned on the bucket ARN being equal and the source account being equal, with nothing looser', () => {
            const fixture = createReceivingFixture();

            const conditions = s3SendersOf(fixture).all.map((statement) => statement.conditionsByOperator);

            expect(conditions).toEqual([trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), ACCOUNT_ID_REFERENCE)]);
        });

        it('never matches the source ARN with a pattern', () => {
            const fixture = createReceivingFixture();

            const operators = s3SendersOf(fixture).all.flatMap((statement) => Object.keys(statement.conditionsByOperator));

            expect(operators.sort()).toEqual(['ArnEquals', 'StringEquals']);
        });

        it('never contains a wildcard in the source ARN', () => {
            const fixture = createReceivingFixture();

            const sourceArns = s3SendersOf(fixture).all.flatMap((statement) => statement.conditionValuesUnderAnyOperator('aws:SourceArn'));

            expect(sourceArns).toHaveLength(1);
            expect(sourceArns.filter((sourceArn) => /[*?]/.test(sourceArn))).toEqual([]);
        });

        it('is never accompanied by a statement for S3 that checks the bucket alone', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);

            const withoutAccount = s3SendersOf(fixture).where(
                (statement) => statement.conditionValues('StringEquals', 'aws:SourceAccount').length === 0
            );

            expect(withoutAccount.size).toBe(0);
        });
    });

    describe('the principals allowed on the ingest queue', () => {
        it('are only the S3 service and the SNS service however the crawlio is wired', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
            fixture.crawlio.subscribeTo(new Topic(fixture.stack, 'SourceTopic'));

            const allowed = fixture.resources.queuePolicyStatements(fixture.resources.ingestQueue()).allowed;

            expect(sortedUnique(allowed.all.flatMap((statement) => statement.principalServices))).toEqual([
                S3_SERVICE_PRINCIPAL,
                SNS_SERVICE_PRINCIPAL
            ]);
            expect(allowed.where((statement) => statement.principalServices.length !== 1).size).toBe(0);
        });
    });

    describe('several buckets and prefixes', () => {
        it.each([
            ['two prefixes', [LAKE_PREFIXES[0], LAKE_PREFIXES[1]]],
            ['three prefixes', [LAKE_PREFIXES[0], LAKE_PREFIXES[1], 'lake/customers/']]
        ])('allows S3 to send from one bucket in a single statement for %s', (_label, prefixes) => {
            const fixture = createFixture();
            prefixes.forEach((prefix) => fixture.crawlio.receiveFrom(fixture.lakeBucket, prefix));

            const conditions = s3SendersOf(fixture).all.map((statement) => statement.conditionsByOperator);

            expect(conditions).toEqual([trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), ACCOUNT_ID_REFERENCE)]);
        });

        it('allows S3 to send from each of two buckets in a statement of its own with its own conditions', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
            const buckets = [fixture.lakeBucket, fixture.landingBucket];

            const s3Senders = s3SendersOf(fixture);

            expect(s3Senders.size).toBe(2);
            expect(conditionsBySourceArn(s3Senders)).toEqual(
                Object.fromEntries(
                    buckets.map((bucket) => [
                        fixture.canonical(bucket.bucketArn),
                        trustedSourceConditions(fixture.canonical(bucket.bucketArn), ACCOUNT_ID_REFERENCE)
                    ])
                )
            );
        });

        it('keeps one statement per bucket when the calls for the buckets alternate', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
            fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[1]);

            expect(s3SendersOf(fixture).size).toBe(2);
        });

        it('creates the bucket notifications of both buckets only after the ingest queue policy', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
            const { resources } = fixture;

            const [queuePolicy] = resources.queuePoliciesOf(resources.ingestQueue());
            const notifications = resources.ofType(BUCKET_NOTIFICATIONS);

            expect(notifications).toHaveLength(2);
            expect(notifications.map((resource) => resources.dependenciesOf(resource))).toEqual([
                expect.arrayContaining([queuePolicy.logicalId]),
                expect.arrayContaining([queuePolicy.logicalId])
            ]);
        });
    });

    describe.each(TRUST_SCENARIOS)('over $name', ({ createScenarioFixture, bucketIn, owningAccount }) => {
        it('trusts exactly the bucket ARN and the account that owns the bucket', () => {
            const fixture = createScenarioFixture();
            const bucket = bucketIn(fixture);
            fixture.crawlio.receiveFrom(bucket, 'lake/inventory/');

            const conditions = s3SendersOf(fixture).all.map((statement) => statement.conditionsByOperator);

            expect(conditions).toEqual([trustedSourceConditions(fixture.canonical(bucket.bucketArn), owningAccount)]);
        });

        it('creates the bucket notifications only after the ingest queue policy', () => {
            const fixture = createScenarioFixture();
            fixture.crawlio.receiveFrom(bucketIn(fixture), 'lake/inventory/');
            const { resources } = fixture;

            const queuePolicies = resources.queuePoliciesOf(resources.ingestQueue());
            const [notifications] = resources.ofType(BUCKET_NOTIFICATIONS);

            expect(queuePolicies).toHaveLength(1);
            expect(resources.dependenciesOf(notifications)).toContain(queuePolicies[0].logicalId);
        });
    });
});
