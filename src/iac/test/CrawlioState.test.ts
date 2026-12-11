import { App, RemovalPolicy, Stack } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { IGrantable, Role, ServicePrincipal } from 'aws-cdk-lib/aws-iam';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState, CrawlioStateProps } from '../lib';
import { CrawlioFixture, createFixture } from './support/CrawlioFixture';
import { INGEST_HANDLER } from './support/CrawlioFunctions';

const DYNAMODB_TABLE = 'AWS::DynamoDB::Table';
const IAM_POLICY = 'AWS::IAM::Policy';
const S3_BUCKET = 'AWS::S3::Bucket';
const S3_BUCKET_POLICY = 'AWS::S3::BucketPolicy';
const S3_AUTO_DELETE_OBJECTS = 'Custom::S3AutoDeleteObjects';

const STATE_TABLE_IDENTITY = {
    GlobalSecondaryIndexes: Match.arrayWith([Match.objectLike({ IndexName: 'gsi1' })]),
    TimeToLiveSpecification: Match.absent()
};

const OBJECTS_TABLE_IDENTITY = {
    TimeToLiveSpecification: { AttributeName: 'expiresAt', Enabled: true }
};

const ANY_PROPERTIES = {};

interface SynthesizedState {
    readonly stack: Stack;
    readonly state: CrawlioState;
    readonly template: Template;
}

function createStack(): Stack {
    return new Stack(new App(), 'TestStack');
}

function synthesize(props?: CrawlioStateProps, stack: Stack = createStack()): SynthesizedState {
    const state = new CrawlioState(stack, 'State', props);

    return { stack, state, template: Template.fromStack(stack) };
}

function synthesizeWithExistingArchive(props: CrawlioStateProps = {}) {
    const stack = createStack();
    const existingArchive = Bucket.fromBucketName(stack, 'ExistingArchive', 'example-archive');

    return { existingArchive, ...synthesize({ ...props, archiveBucket: existingArchive }, stack) };
}

function synthesizeWithGrant(grant: (state: CrawlioState, grantee: IGrantable) => void): Template {
    const stack = createStack();
    const state = new CrawlioState(stack, 'State');
    grant(state, new Role(stack, 'Grantee', { assumedBy: new ServicePrincipal('lambda.amazonaws.com') }));

    return Template.fromStack(stack);
}

function refsTo(logicalIds: string[]): { Ref: string }[] {
    return logicalIds.map((logicalId) => ({ Ref: logicalId }));
}

function expectStateTable(template: Template, properties: Record<string, unknown>): void {
    template.hasResourceProperties(DYNAMODB_TABLE, { ...STATE_TABLE_IDENTITY, ...properties });
}

function expectObjectsTable(template: Template, properties: Record<string, unknown>): void {
    template.hasResourceProperties(DYNAMODB_TABLE, { ...OBJECTS_TABLE_IDENTITY, ...properties });
}

function expectRemovalPolicies(template: Template, type: string, identity: Record<string, unknown>, policy: string): void {
    template.hasResource(type, { Properties: identity, DeletionPolicy: policy, UpdateReplacePolicy: policy });
}

function resourcesBelow(fixture: CrawlioFixture, tableArn: string): string[] {
    const canonicalTableArn = fixture.canonical(tableArn);

    return fixture.resources.allStatements().resources.filter((resource) => resource.startsWith(`${canonicalTableArn}/`));
}

function logicalIdsOf(template: Template, type: string, identity: Record<string, unknown>): string[] {
    return Object.keys(template.findResources(type, { Properties: identity }));
}

function logicalIdOf(template: Template, type: string, identity: Record<string, unknown>): string {
    const logicalIds = logicalIdsOf(template, type, identity);
    expect(logicalIds).toHaveLength(1);

    return logicalIds[0];
}

describe('CrawlioState', () => {
    describe('state table', () => {
        it('is keyed by a pk partition key and an sk sort key', () => {
            const { template } = synthesize();

            expectStateTable(template, {
                KeySchema: [
                    { AttributeName: 'pk', KeyType: 'HASH' },
                    { AttributeName: 'sk', KeyType: 'RANGE' }
                ]
            });
        });

        it.each(['pk', 'sk', 'gsi1pk', 'gsi1sk'])('declares %s as a string attribute', (attributeName) => {
            const { template } = synthesize();

            expectStateTable(template, {
                AttributeDefinitions: Match.arrayWith([{ AttributeName: attributeName, AttributeType: 'S' }])
            });
        });

        it('bills per request', () => {
            const { template } = synthesize();

            expectStateTable(template, { BillingMode: 'PAY_PER_REQUEST' });
        });

        it('enables point-in-time recovery', () => {
            const { template } = synthesize();

            expectStateTable(template, {
                PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true }
            });
        });

        it('encrypts with the AWS-managed key', () => {
            const { template } = synthesize();

            expectStateTable(template, {
                SSESpecification: Match.objectEquals({ SSEEnabled: true })
            });
        });

        it('has a single gsi1 index keyed by gsi1pk and gsi1sk that projects all attributes', () => {
            const { template } = synthesize();

            expectStateTable(template, {
                GlobalSecondaryIndexes: [
                    {
                        IndexName: 'gsi1',
                        KeySchema: [
                            { AttributeName: 'gsi1pk', KeyType: 'HASH' },
                            { AttributeName: 'gsi1sk', KeyType: 'RANGE' }
                        ],
                        Projection: { ProjectionType: 'ALL' }
                    }
                ]
            });
        });

        it('leaves the table name to CloudFormation', () => {
            const { template } = synthesize();

            expectStateTable(template, { TableName: Match.absent() });
        });

        it('never expires items', () => {
            const { template } = synthesize();

            expectStateTable(template, { TimeToLiveSpecification: Match.absent() });
        });
    });

    describe('objects table', () => {
        it('is keyed by a pk partition key and an sk sort key', () => {
            const { template } = synthesize();

            expectObjectsTable(template, {
                KeySchema: [
                    { AttributeName: 'pk', KeyType: 'HASH' },
                    { AttributeName: 'sk', KeyType: 'RANGE' }
                ]
            });
        });

        it.each(['pk', 'sk', 'gsi1pk', 'gsi1sk'])('declares %s as a string attribute', (attributeName) => {
            const { template } = synthesize();

            expectObjectsTable(template, {
                AttributeDefinitions: Match.arrayWith([{ AttributeName: attributeName, AttributeType: 'S' }])
            });
        });

        it('bills per request', () => {
            const { template } = synthesize();

            expectObjectsTable(template, { BillingMode: 'PAY_PER_REQUEST' });
        });

        it('encrypts with the AWS-managed key', () => {
            const { template } = synthesize();

            expectObjectsTable(template, {
                SSESpecification: Match.objectEquals({ SSEEnabled: true })
            });
        });

        it('expires items through the expiresAt time-to-live attribute', () => {
            const { template } = synthesize();

            expectObjectsTable(template, {
                TimeToLiveSpecification: { AttributeName: 'expiresAt', Enabled: true }
            });
        });

        it('has a single gsi1 index keyed by gsi1pk and gsi1sk that projects all attributes', () => {
            const { template } = synthesize();

            expectObjectsTable(template, {
                GlobalSecondaryIndexes: [
                    {
                        IndexName: 'gsi1',
                        KeySchema: [
                            { AttributeName: 'gsi1pk', KeyType: 'HASH' },
                            { AttributeName: 'gsi1sk', KeyType: 'RANGE' }
                        ],
                        Projection: { ProjectionType: 'ALL' }
                    }
                ]
            });
        });

        it('has no local secondary index', () => {
            const { template } = synthesize();

            expectObjectsTable(template, { LocalSecondaryIndexes: Match.absent() });
        });

        it('leaves the table name to CloudFormation', () => {
            const { template } = synthesize();

            expectObjectsTable(template, { TableName: Match.absent() });
        });

        it('enables point-in-time recovery', () => {
            const { template } = synthesize();

            expectObjectsTable(template, { PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true }});
        });
    });

    describe('archive bucket created by the construct', () => {
        it('creates exactly one bucket', () => {
            const { template } = synthesize();

            template.resourceCountIs(S3_BUCKET, 1);
        });

        it('blocks all public access', () => {
            const { template } = synthesize();

            template.hasResourceProperties(S3_BUCKET, {
                PublicAccessBlockConfiguration: {
                    BlockPublicAcls: true,
                    BlockPublicPolicy: true,
                    IgnorePublicAcls: true,
                    RestrictPublicBuckets: true
                }
            });
        });

        it('encrypts with S3-managed keys', () => {
            const { template } = synthesize();

            template.hasResourceProperties(S3_BUCKET, {
                BucketEncryption: {
                    ServerSideEncryptionConfiguration: [
                        { ServerSideEncryptionByDefault: { SSEAlgorithm: 'AES256' }}
                    ]
                }
            });
        });

        it('enables versioning', () => {
            const { template } = synthesize();

            template.hasResourceProperties(S3_BUCKET, {
                VersioningConfiguration: { Status: 'Enabled' }
            });
        });

        it('leaves the bucket name to CloudFormation', () => {
            const { template } = synthesize();

            template.hasResourceProperties(S3_BUCKET, { BucketName: Match.absent() });
        });

        it('denies requests that do not use a secure transport', () => {
            const { template } = synthesize();

            template.hasResourceProperties(S3_BUCKET_POLICY, {
                Bucket: { Ref: logicalIdOf(template, S3_BUCKET, ANY_PROPERTIES) },
                PolicyDocument: {
                    Statement: Match.arrayWith([
                        Match.objectLike({
                            Effect: 'Deny',
                            Principal: { AWS: '*' },
                            Condition: { Bool: { 'aws:SecureTransport': 'false' }}
                        })
                    ])
                }
            });
        });
    });

    describe('existing archive bucket', () => {
        it('creates no bucket of its own', () => {
            const { template } = synthesizeWithExistingArchive();

            template.resourceCountIs(S3_BUCKET, 0);
        });

        it('exposes the supplied bucket as the archive bucket', () => {
            const { existingArchive, state } = synthesizeWithExistingArchive();

            expect(state.archiveBucket).toBe(existingArchive);
        });

        it('still creates both tables', () => {
            const { template } = synthesizeWithExistingArchive();

            template.resourceCountIs(DYNAMODB_TABLE, 2);
        });

        it('creates no bucket policy of its own', () => {
            const { template } = synthesizeWithExistingArchive();

            template.resourceCountIs(S3_BUCKET_POLICY, 0);
        });
    });

    describe('removal policy', () => {
        describe('by default', () => {
            it('retains the state table', () => {
                const { template } = synthesize();

                expectRemovalPolicies(template, DYNAMODB_TABLE, STATE_TABLE_IDENTITY, 'Retain');
            });

            it('retains the objects table', () => {
                const { template } = synthesize();

                expectRemovalPolicies(template, DYNAMODB_TABLE, OBJECTS_TABLE_IDENTITY, 'Retain');
            });

            it('retains the archive bucket', () => {
                const { template } = synthesize();

                expectRemovalPolicies(template, S3_BUCKET, ANY_PROPERTIES, 'Retain');
            });
        });

        describe('when set to DESTROY', () => {
            const destroyProps: CrawlioStateProps = { removalPolicy: RemovalPolicy.DESTROY, acknowledgeRecoveryLoss: true };

            it('deletes the state table with the stack', () => {
                const { template } = synthesize(destroyProps);

                template.hasResource(DYNAMODB_TABLE, { Properties: STATE_TABLE_IDENTITY, DeletionPolicy: 'Delete' });
            });

            it('deletes the objects table with the stack', () => {
                const { template } = synthesize(destroyProps);

                template.hasResource(DYNAMODB_TABLE, { Properties: OBJECTS_TABLE_IDENTITY, DeletionPolicy: 'Delete' });
            });

            it('deletes the archive bucket with the stack', () => {
                const { template } = synthesize(destroyProps);

                template.hasResource(S3_BUCKET, { DeletionPolicy: 'Delete' });
            });

            it('does not empty the archive bucket automatically', () => {
                const { template } = synthesize(destroyProps);

                template.resourceCountIs(S3_AUTO_DELETE_OBJECTS, 0);
            });
        });

        describe('with an existing archive bucket', () => {
            it('retains both tables by default', () => {
                const { template } = synthesizeWithExistingArchive();

                expectRemovalPolicies(template, DYNAMODB_TABLE, STATE_TABLE_IDENTITY, 'Retain');
                expectRemovalPolicies(template, DYNAMODB_TABLE, OBJECTS_TABLE_IDENTITY, 'Retain');
            });

            it('deletes both tables with the stack when set to DESTROY', () => {
                const { template } = synthesizeWithExistingArchive({ removalPolicy: RemovalPolicy.DESTROY, acknowledgeRecoveryLoss: true });

                expectRemovalPolicies(template, DYNAMODB_TABLE, STATE_TABLE_IDENTITY, 'Delete');
                expectRemovalPolicies(template, DYNAMODB_TABLE, OBJECTS_TABLE_IDENTITY, 'Delete');
            });

            it('creates nothing for the supplied bucket when set to DESTROY', () => {
                const { template } = synthesizeWithExistingArchive({ removalPolicy: RemovalPolicy.DESTROY, acknowledgeRecoveryLoss: true });

                template.resourceCountIs(S3_BUCKET, 0);
                template.resourceCountIs(S3_BUCKET_POLICY, 0);
                template.resourceCountIs(S3_AUTO_DELETE_OBJECTS, 0);
            });
        });

        describe('when set to RETAIN explicitly', () => {
            const retainProps: CrawlioStateProps = { removalPolicy: RemovalPolicy.RETAIN };

            it.each([
                ['state table', DYNAMODB_TABLE, STATE_TABLE_IDENTITY],
                ['objects table', DYNAMODB_TABLE, OBJECTS_TABLE_IDENTITY],
                ['archive bucket', S3_BUCKET, ANY_PROPERTIES]
            ])('retains the %s', (_resource, type, identity) => {
                const { template } = synthesize(retainProps);

                expectRemovalPolicies(template, type, identity, 'Retain');
            });
        });

        describe.each([
            ['SNAPSHOT', RemovalPolicy.SNAPSHOT, /snapshot/i],
            ['RETAIN_ON_UPDATE_OR_DELETE', RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE, /retain[-_ ]on[-_ ]update[-_ ]or[-_ ]delete/i]
        ])('when set to the unsupported %s', (_name, removalPolicy, rejectedValue) => {
            const unsupportedProps: CrawlioStateProps = { removalPolicy };

            it('throws at construction', () => {
                expect(() => synthesize(unsupportedProps)).toThrow();
            });

            it('names the rejected value in the message', () => {
                expect(() => synthesize(unsupportedProps)).toThrow(rejectedValue);
            });

            it('says that only RETAIN or DESTROY are supported', () => {
                expect(() => synthesize(unsupportedProps)).toThrow(/RETAIN/);
                expect(() => synthesize(unsupportedProps)).toThrow(/DESTROY/);
            });

            it('throws at construction with an existing archive bucket as well', () => {
                expect(() => synthesizeWithExistingArchive(unsupportedProps)).toThrow(/RETAIN.*DESTROY|DESTROY.*RETAIN/);
            });
        });
    });

    describe('exposed resources', () => {
        it('creates two tables, one bucket and one bucket policy by default', () => {
            const { template } = synthesize();

            template.resourceCountIs(DYNAMODB_TABLE, 2);
            template.resourceCountIs(S3_BUCKET, 1);
            template.resourceCountIs(S3_BUCKET_POLICY, 1);
        });

        it('exposes the state table', () => {
            const { stack, state, template } = synthesize();

            expect(stack.resolve(state.stateTable.tableName)).toEqual({
                Ref: logicalIdOf(template, DYNAMODB_TABLE, STATE_TABLE_IDENTITY)
            });
        });

        it('exposes the objects table', () => {
            const { stack, state, template } = synthesize();

            expect(stack.resolve(state.objectsTable.tableName)).toEqual({
                Ref: logicalIdOf(template, DYNAMODB_TABLE, OBJECTS_TABLE_IDENTITY)
            });
        });

        it('exposes the archive bucket it created', () => {
            const { stack, state, template } = synthesize();

            expect(stack.resolve(state.archiveBucket.bucketName)).toEqual({
                Ref: logicalIdOf(template, S3_BUCKET, ANY_PROPERTIES)
            });
        });
    });

    describe('several instances in one stack', () => {
        function synthesizeTwoInstances() {
            const stack = createStack();
            const first = new CrawlioState(stack, 'First');
            const second = new CrawlioState(stack, 'Second');

            return { stack, first, second, template: Template.fromStack(stack) };
        }

        it('creates separate tables and buckets named by CloudFormation', () => {
            const { template } = synthesizeTwoInstances();

            template.resourcePropertiesCountIs(DYNAMODB_TABLE, { TableName: Match.absent() }, 4);
            template.resourcePropertiesCountIs(S3_BUCKET, { BucketName: Match.absent() }, 2);
            template.resourceCountIs(S3_BUCKET_POLICY, 2);
        });

        it('exposes each instance its own state table', () => {
            const { stack, first, second, template } = synthesizeTwoInstances();

            const stateTableIds = logicalIdsOf(template, DYNAMODB_TABLE, STATE_TABLE_IDENTITY);

            expect(stateTableIds).toHaveLength(2);
            expect([stack.resolve(first.stateTable.tableName), stack.resolve(second.stateTable.tableName)])
                .toEqual(expect.arrayContaining(refsTo(stateTableIds)));
        });

        it('exposes each instance its own objects table', () => {
            const { stack, first, second, template } = synthesizeTwoInstances();

            const objectsTableIds = logicalIdsOf(template, DYNAMODB_TABLE, OBJECTS_TABLE_IDENTITY);

            expect(objectsTableIds).toHaveLength(2);
            expect([stack.resolve(first.objectsTable.tableName), stack.resolve(second.objectsTable.tableName)])
                .toEqual(expect.arrayContaining(refsTo(objectsTableIds)));
        });

        it('exposes each instance its own archive bucket', () => {
            const { stack, first, second, template } = synthesizeTwoInstances();

            const archiveBucketIds = logicalIdsOf(template, S3_BUCKET, ANY_PROPERTIES);

            expect(archiveBucketIds).toHaveLength(2);
            expect([stack.resolve(first.archiveBucket.bucketName), stack.resolve(second.archiveBucket.bucketName)])
                .toEqual(expect.arrayContaining(refsTo(archiveBucketIds)));
        });
    });

    describe('data access grants', () => {
        it('extends read/write access on the state table to its gsi1 index', () => {
            const template = synthesizeWithGrant(({ stateTable }, grantee) => stateTable.grantReadWriteData(grantee));
            const stateTableArn = { 'Fn::GetAtt': [logicalIdOf(template, DYNAMODB_TABLE, STATE_TABLE_IDENTITY), 'Arn']};

            template.hasResourceProperties(IAM_POLICY, {
                PolicyDocument: {
                    Statement: Match.arrayWith([
                        Match.objectLike({
                            Action: Match.arrayWith(['dynamodb:Query']),
                            Resource: [stateTableArn, { 'Fn::Join': ['', [stateTableArn, '/index/*']]}]
                        })
                    ])
                }
            });
        });
    });

    describe('state tables in a stack with a crawlio', () => {
        it.each(['dynamodb:PutItem', 'dynamodb:UpdateItem'])(
            'lets the ingest function use %s on the objects table',
            (action) => {
                const fixture = createFixture();

                const resources = fixture.resources.permissionsOfFunction(INGEST_HANDLER).allowed.granting(action).resources;

                expect(resources).toContain(fixture.canonical(fixture.state.objectsTable.tableArn));
            }
        );

        it('grants no policy anything on the objects table indexes', () => {
            const fixture = createFixture();

            expect(resourcesBelow(fixture, fixture.state.objectsTable.tableArn)).toEqual([]);
        });

        it('keeps granting the state table gsi1 index to the functions', () => {
            const fixture = createFixture();
            const { stateTable } = fixture.state;

            expect(resourcesBelow(fixture, stateTable.tableArn)).toEqual([fixture.canonical(`${stateTable.tableArn}/index/*`)]);
        });
    });
});
