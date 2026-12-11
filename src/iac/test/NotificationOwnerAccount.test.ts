import { Aws, CfnOutput, CfnParameter, Fn, Stack } from 'aws-cdk-lib';
import { IBucket } from 'aws-cdk-lib/aws-s3';
import { ReceiveFromOptions } from '../lib';
import { IMPORTED_BUCKET_ACCOUNT, STACK_ENVIRONMENT, bucketImportedWithAccount } from './support/BucketOwners';
import { ACCOUNT_ID_REFERENCE, SOURCE_EVENTS } from './support/CrawlioContract';
import {
    CrawlioFixture,
    LAKE_PREFIXES,
    LANDING_PREFIXES,
    createFixture,
    createFixtureInEnvironment
} from './support/CrawlioFixture';
import { PolicyStatements } from './support/PolicyStatements';
import { ConditionsByOperator, conditionsBySourceArn, s3SendersOf, trustedSourceConditions } from './support/S3Senders';
import { canonicalForm } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

const BUCKET_NOTIFICATIONS = 'Custom::S3BucketNotifications';
const OWNER_ACCOUNT = '555566667777';
const OTHER_OWNER_ACCOUNT = '999988887777';
const LEADING_ZERO_ACCOUNT = '000123456789';
const [FIRST_PREFIX, SECOND_PREFIX] = LAKE_PREFIXES;

interface ReceiveCall {
    readonly prefix: string;
    readonly options?: ReceiveFromOptions;
}

interface OwnerScenario {
    readonly name: string;
    readonly createScenarioFixture: () => CrawlioFixture;
    readonly bucketIn: (fixture: CrawlioFixture) => IBucket;
    readonly calls: readonly ReceiveCall[];
}

interface ConflictScenario extends OwnerScenario {
    readonly accounts: readonly string[];
}

interface AgreementScenario extends OwnerScenario {
    readonly account: string;
    readonly prefixes: readonly string[];
}

interface TokenScenario {
    readonly name: string;
    readonly tokenIn: (stack: Stack) => string;
}

function ownedBy(ownerAccount: string): ReceiveFromOptions {
    return { ownerAccount };
}

function parameterValueIn(stack: Stack): string {
    const parameter = new CfnParameter(stack, 'OwnerParameter');
    new CfnOutput(stack, 'OwnerOutput', { value: parameter.valueAsString });

    return parameter.valueAsString;
}

const UNRESOLVED_OWNER_ACCOUNTS: readonly TokenScenario[] = [
    { name: 'a CloudFormation parameter', tokenIn: parameterValueIn },
    { name: 'the pseudo parameter for the account id', tokenIn: () => Aws.ACCOUNT_ID },
    { name: 'the account of an environment-agnostic stack', tokenIn: (stack) => stack.account },
    { name: 'an exported value', tokenIn: () => Fn.importValue('example-owner-account') }
];

const MALFORMED_OWNER_ACCOUNTS = [
    '12345678901',
    '1234567890123',
    '12345678901a',
    '',
    ' 123456789012',
    '123456789012 ',
    '1234-5678-9012',
    'arn:aws:iam::123456789012:root',
    '١٢٣٤٥٦٧٨٩٠١٢',
    '１２３４５６７８９０１２'
];

const INVISIBLY_MALFORMED_OWNER_ACCOUNTS = ['123456789012\n', '\t123456789012', '123456789012\u0000'];

const CONFLICTS: readonly ConflictScenario[] = [
    {
        name: 'two different owner accounts for the same prefix',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [
            { prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) },
            { prefix: FIRST_PREFIX, options: ownedBy(OTHER_OWNER_ACCOUNT) }
        ],
        accounts: [OWNER_ACCOUNT, OTHER_OWNER_ACCOUNT]
    },
    {
        name: 'two different owner accounts for another prefix',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [
            { prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) },
            { prefix: SECOND_PREFIX, options: ownedBy(OTHER_OWNER_ACCOUNT) }
        ],
        accounts: [OWNER_ACCOUNT, OTHER_OWNER_ACCOUNT]
    },
    {
        name: 'an owner account that differs from the account of the imported bucket',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        calls: [{ prefix: FIRST_PREFIX }, { prefix: SECOND_PREFIX, options: ownedBy(OTHER_OWNER_ACCOUNT) }],
        accounts: [IMPORTED_BUCKET_ACCOUNT, OTHER_OWNER_ACCOUNT]
    },
    {
        name: 'the account of the imported bucket after an owner account that differs from it',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        calls: [{ prefix: FIRST_PREFIX, options: ownedBy(OTHER_OWNER_ACCOUNT) }, { prefix: SECOND_PREFIX }],
        accounts: [OTHER_OWNER_ACCOUNT, IMPORTED_BUCKET_ACCOUNT]
    },
    {
        name: 'the account of the stack environment after an owner account that differs from it',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [{ prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) }, { prefix: SECOND_PREFIX }],
        accounts: [OWNER_ACCOUNT, STACK_ENVIRONMENT.account]
    },
    {
        name: 'an owner account that differs from the account of the stack environment for the same prefix',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [{ prefix: FIRST_PREFIX }, { prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) }],
        accounts: [STACK_ENVIRONMENT.account, OWNER_ACCOUNT]
    }
];

const AGREEMENTS: readonly AgreementScenario[] = [
    {
        name: 'the same owner account repeated for the same prefix',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [
            { prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) },
            { prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) }
        ],
        account: OWNER_ACCOUNT,
        prefixes: [FIRST_PREFIX]
    },
    {
        name: 'the same owner account for two prefixes',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [
            { prefix: FIRST_PREFIX, options: ownedBy(OWNER_ACCOUNT) },
            { prefix: SECOND_PREFIX, options: ownedBy(OWNER_ACCOUNT) }
        ],
        account: OWNER_ACCOUNT,
        prefixes: [FIRST_PREFIX, SECOND_PREFIX]
    },
    {
        name: 'an owner account equal to the account of the imported bucket after the bucket alone',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        calls: [{ prefix: FIRST_PREFIX }, { prefix: SECOND_PREFIX, options: ownedBy(IMPORTED_BUCKET_ACCOUNT) }],
        account: IMPORTED_BUCKET_ACCOUNT,
        prefixes: [FIRST_PREFIX, SECOND_PREFIX]
    },
    {
        name: 'the bucket alone after an owner account equal to the account of the imported bucket',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        calls: [{ prefix: FIRST_PREFIX, options: ownedBy(IMPORTED_BUCKET_ACCOUNT) }, { prefix: SECOND_PREFIX }],
        account: IMPORTED_BUCKET_ACCOUNT,
        prefixes: [FIRST_PREFIX, SECOND_PREFIX]
    },
    {
        name: 'the same prefix repeated through another route to the same account',
        createScenarioFixture: () => createFixture(),
        bucketIn: (fixture) => bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT),
        calls: [{ prefix: FIRST_PREFIX }, { prefix: FIRST_PREFIX, options: ownedBy(IMPORTED_BUCKET_ACCOUNT) }],
        account: IMPORTED_BUCKET_ACCOUNT,
        prefixes: [FIRST_PREFIX]
    },
    {
        name: 'an owner account equal to the account of the stack environment',
        createScenarioFixture: () => createFixtureInEnvironment(STACK_ENVIRONMENT),
        bucketIn: (fixture) => fixture.lakeBucket,
        calls: [{ prefix: FIRST_PREFIX, options: ownedBy(STACK_ENVIRONMENT.account) }, { prefix: SECOND_PREFIX }],
        account: STACK_ENVIRONMENT.account,
        prefixes: [FIRST_PREFIX, SECOND_PREFIX]
    }
];

function receiveAll(fixture: CrawlioFixture, bucket: IBucket, calls: readonly ReceiveCall[]): void {
    calls.forEach(({ prefix, options }) => fixture.crawlio.receiveFrom(bucket, prefix, options));
}

function notificationRulesOf(fixture: CrawlioFixture): string[] {
    return fixture.resources.notificationRulesOf(fixture.resources.only(BUCKET_NOTIFICATIONS));
}

function expectedRulesFor(fixture: CrawlioFixture, prefixes: readonly string[]): string[] {
    const ingestQueueArn = canonicalForm(fixture.resources.arnOf(fixture.resources.ingestQueue()));

    return prefixes.flatMap((prefix) => SOURCE_EVENTS.map((event) => `${event} prefix=${prefix} ${ingestQueueArn}`)).sort();
}

function trustOf(fixture: CrawlioFixture): ConditionsByOperator[] {
    return s3SendersOf(fixture).all.map((statement) => statement.conditionsByOperator);
}

function expectNothingReceived(fixture: CrawlioFixture): void {
    expect(fixture.resources.ofType(BUCKET_NOTIFICATIONS)).toHaveLength(0);
    expect(s3SendersOf(fixture).size).toBe(0);
}

function allowedOnIngestQueue(fixture: CrawlioFixture): PolicyStatements {
    return fixture.resources.queuePolicyStatements(fixture.resources.ingestQueue()).allowed;
}

function sourceArnWithoutSourceAccountIn(allowed: PolicyStatements): PolicyStatements {
    return allowed.where(
        (statement) =>
            statement.conditionValuesUnderAnyOperator('aws:SourceArn').length > 0 &&
            statement.conditionValues('StringEquals', 'aws:SourceAccount').length === 0
    );
}

describe('Crawlio receiveFrom owner account', () => {
    describe('naming the account that owns the bucket', () => {
        it('trusts the account it names in place of the account of the stack', () => {
            const fixture = createFixture();

            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));

            expect(trustOf(fixture)).toEqual([trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), OWNER_ACCOUNT)]);
        });

        it('trusts the account it names in place of the account of the stack environment', () => {
            const fixture = createFixtureInEnvironment(STACK_ENVIRONMENT);

            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));

            expect(trustOf(fixture)).toEqual([trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), OWNER_ACCOUNT)]);
        });

        it('trusts the account it names in place of the account of an imported bucket', () => {
            const fixture = createFixture();
            const bucket = bucketImportedWithAccount(fixture, IMPORTED_BUCKET_ACCOUNT);

            fixture.crawlio.receiveFrom(bucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));

            expect(trustOf(fixture)).toEqual([trustedSourceConditions(fixture.canonical(bucket.bucketArn), OWNER_ACCOUNT)]);
        });

        it('accepts an account that starts with zeros', () => {
            const fixture = createFixture();

            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(LEADING_ZERO_ACCOUNT));

            expect(trustOf(fixture)).toEqual([
                trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), LEADING_ZERO_ACCOUNT)
            ]);
        });

        it('falls back to the account of the stack when the options name no account', () => {
            const fixture = createFixture();

            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, {});

            expect(trustOf(fixture)).toEqual([trustedSourceConditions(fixture.canonical(fixture.lakeBucket.bucketArn), ACCOUNT_ID_REFERENCE)]);
        });

        it('applies to the bucket it is given for and to no other bucket', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
            const [lakeArn, landingArn] = [fixture.lakeBucket, fixture.landingBucket].map((bucket) => fixture.canonical(bucket.bucketArn));

            expect(conditionsBySourceArn(s3SendersOf(fixture))).toEqual({
                [lakeArn]: trustedSourceConditions(lakeArn, OWNER_ACCOUNT),
                [landingArn]: trustedSourceConditions(landingArn, ACCOUNT_ID_REFERENCE)
            });
        });

        it('lets each bucket have its own owner account', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));
            fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0], ownedBy(OTHER_OWNER_ACCOUNT));
            const [lakeArn, landingArn] = [fixture.lakeBucket, fixture.landingBucket].map((bucket) => fixture.canonical(bucket.bucketArn));

            expect(conditionsBySourceArn(s3SendersOf(fixture))).toEqual({
                [lakeArn]: trustedSourceConditions(lakeArn, OWNER_ACCOUNT),
                [landingArn]: trustedSourceConditions(landingArn, OTHER_OWNER_ACCOUNT)
            });
        });

        it('keeps the notification rules of the prefix as they are without an owner account', () => {
            const fixture = createFixture();

            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));

            expect(notificationRulesOf(fixture)).toEqual(expectedRulesFor(fixture, [FIRST_PREFIX]));
        });

        it('creates the bucket notifications only after the ingest queue policy', () => {
            const fixture = createFixture();
            fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));
            const { resources } = fixture;

            const queuePolicies = resources.queuePoliciesOf(resources.ingestQueue());

            expect(queuePolicies).toHaveLength(1);
            expect(resources.dependenciesOf(resources.only(BUCKET_NOTIFICATIONS))).toContain(queuePolicies[0].logicalId);
        });
    });

    describe.each(UNRESOLVED_OWNER_ACCOUNTS)('given $name as the owner account', ({ tokenIn }) => {
        it('is rejected for naming a value that is not a literal known at synth time', () => {
            const fixture = createFixture();
            const ownerAccount = tokenIn(fixture.stack);

            const message = messageThrownBy(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(ownerAccount)));

            expect(message).toContain('ownerAccount');
            expect(message).toMatch(/literal/i);
            expect(message).toMatch(/synth/i);
        });

        it('says to omit ownerAccount to use the account of the stack', () => {
            const fixture = createFixture();
            const ownerAccount = tokenIn(fixture.stack);

            const message = messageThrownBy(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(ownerAccount)));

            expect(message).toMatch(/omit/i);
            expect(message).toMatch(/stack account|account of the stack/i);
        });

        it('leaves the template without notifications and without a statement for S3', () => {
            const fixture = createFixture();
            const ownerAccount = tokenIn(fixture.stack);

            messageThrownBy(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(ownerAccount)));

            expectNothingReceived(fixture);
        });
    });

    describe('given a malformed owner account', () => {
        it.each(MALFORMED_OWNER_ACCOUNTS)('rejects %j naming ownerAccount and the value', (ownerAccount) => {
            const fixture = createFixture();

            const message = messageThrownBy(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(ownerAccount)));

            expect(message).toContain('ownerAccount');
            expect(message).toContain(ownerAccount);
        });

        it.each(INVISIBLY_MALFORMED_OWNER_ACCOUNTS)('rejects %j naming ownerAccount', (ownerAccount) => {
            const fixture = createFixture();

            const message = messageThrownBy(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(ownerAccount)));

            expect(message).toContain('ownerAccount');
        });

        it.each([...MALFORMED_OWNER_ACCOUNTS, ...INVISIBLY_MALFORMED_OWNER_ACCOUNTS])(
            'leaves the template without notifications and without a statement for S3 after rejecting %j',
            (ownerAccount) => {
                const fixture = createFixture();

                messageThrownBy(() => fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(ownerAccount)));

                expectNothingReceived(fixture);
            }
        );
    });

    describe('a bucket with one owner', () => {
        describe.each(CONFLICTS)('given $name', ({ createScenarioFixture, bucketIn, calls, accounts }) => {
            const [firstCall, secondCall] = calls;

            it('rejects the second call naming both accounts', () => {
                const fixture = createScenarioFixture();
                const bucket = bucketIn(fixture);
                fixture.crawlio.receiveFrom(bucket, firstCall.prefix, firstCall.options);

                const message = messageThrownBy(() => fixture.crawlio.receiveFrom(bucket, secondCall.prefix, secondCall.options));

                accounts.forEach((account) => expect(message).toContain(account));
            });

            it('keeps only the notifications and the trust of the first call', () => {
                const fixture = createScenarioFixture();
                const bucket = bucketIn(fixture);
                fixture.crawlio.receiveFrom(bucket, firstCall.prefix, firstCall.options);

                messageThrownBy(() => fixture.crawlio.receiveFrom(bucket, secondCall.prefix, secondCall.options));

                expect(notificationRulesOf(fixture)).toEqual(expectedRulesFor(fixture, [firstCall.prefix]));
                expect(trustOf(fixture)).toEqual([trustedSourceConditions(fixture.canonical(bucket.bucketArn), accounts[0])]);
            });
        });

        describe.each(AGREEMENTS)('given $name', ({ createScenarioFixture, bucketIn, calls, account, prefixes }) => {
            it('accepts every call and keeps the notification rules of every prefix once', () => {
                const fixture = createScenarioFixture();
                const bucket = bucketIn(fixture);

                receiveAll(fixture, bucket, calls);

                expect(notificationRulesOf(fixture)).toEqual(expectedRulesFor(fixture, prefixes));
            });

            it('trusts the bucket and its account in a single statement', () => {
                const fixture = createScenarioFixture();
                const bucket = bucketIn(fixture);

                receiveAll(fixture, bucket, calls);

                expect(trustOf(fixture)).toEqual([trustedSourceConditions(fixture.canonical(bucket.bucketArn), account)]);
            });

            it('allows nothing on the ingest queue that checks the source ARN without the source account', () => {
                const fixture = createScenarioFixture();
                const bucket = bucketIn(fixture);

                receiveAll(fixture, bucket, calls);

                expect(allowedOnIngestQueue(fixture).size).toBe(1);
                expect(sourceArnWithoutSourceAccountIn(allowedOnIngestQueue(fixture)).size).toBe(0);
            });
        });

        describe('given two prefixes of one bucket and a prefix of another bucket with an owner account of their own', () => {
            const createInterleavedFixture = (): CrawlioFixture => {
                const fixture = createFixture();
                fixture.crawlio.receiveFrom(fixture.lakeBucket, FIRST_PREFIX, ownedBy(OWNER_ACCOUNT));
                fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0], ownedBy(OTHER_OWNER_ACCOUNT));
                fixture.crawlio.receiveFrom(fixture.lakeBucket, SECOND_PREFIX, ownedBy(OWNER_ACCOUNT));

                return fixture;
            };

            it('keeps one statement per bucket with the source ARN and the source account of that bucket', () => {
                const fixture = createInterleavedFixture();
                const [lakeArn, landingArn] = [fixture.lakeBucket, fixture.landingBucket].map((bucket) => fixture.canonical(bucket.bucketArn));

                expect(conditionsBySourceArn(s3SendersOf(fixture))).toEqual({
                    [lakeArn]: trustedSourceConditions(lakeArn, OWNER_ACCOUNT),
                    [landingArn]: trustedSourceConditions(landingArn, OTHER_OWNER_ACCOUNT)
                });
                expect(s3SendersOf(fixture).size).toBe(2);
            });

            it('allows nothing on the ingest queue that checks the source ARN without the source account', () => {
                const fixture = createInterleavedFixture();

                expect(allowedOnIngestQueue(fixture).size).toBe(2);
                expect(sourceArnWithoutSourceAccountIn(allowedOnIngestQueue(fixture)).size).toBe(0);
            });
        });
    });
});
