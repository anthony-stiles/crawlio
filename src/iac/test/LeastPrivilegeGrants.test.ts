import { Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { Key } from 'aws-cdk-lib/aws-kms';
import { Bucket, BucketEncryption, IBucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState } from '../lib';
import {
    GLUE_READ_ACTIONS,
    GLUE_UNCALLED_ACTIONS,
    GLUE_WRITE_ACTIONS,
    STATE_READ_WRITE_ACTIONS,
    STATE_RECORD_ACTIONS,
    UNUSED_DYNAMODB_ACTIONS
} from './support/CrawlioContract';
import { ARCHIVE_BUCKET_NAME, CrawlioFixture, createFixture, createFixtureWithState, StateFactory } from './support/CrawlioFixture';
import {
    APPLY_PARTITION_HANDLER,
    INGEST_HANDLER,
    LIST_TABLES_HANDLER,
    PLAN_TABLE_HANDLER,
    SUMMARIZE_RUN_HANDLER
} from './support/CrawlioFunctions';
import { CrawlioResources } from './support/CrawlioResources';
import { ExampleStackResources } from './support/ExampleStackResources';
import { PolicyStatements } from './support/PolicyStatements';
import { FIXTURE_ROLE_SCENARIOS, OVERFLOWING_ROLE_SCENARIO, RuntimeRoleScenario } from './support/RuntimeRoleScenarios';
import { RuntimeRoles } from './support/RuntimeRoles';
import { StateWithReplacedArchiveBucket } from './support/StateWithReplacedArchiveBucket';
import { sortedUnique } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

interface ArchiveBucketCase {
    readonly name: string;
    readonly archiveBucketIn: (stack: Stack) => IBucket;
}

const SYNTHESIZED_FUNCTION = 'AWS::Lambda::Function';
const UNNEEDED_ACTIONS = [...UNUSED_DYNAMODB_ACTIONS, ...GLUE_UNCALLED_ACTIONS];
const STATE_USERS = [
    { name: 'ingest', handler: INGEST_HANDLER },
    { name: 'apply_partition', handler: APPLY_PARTITION_HANDLER }
];
const GLUE_WRITERS = STATE_USERS.map((user) => ({ ...user, actions: [...GLUE_READ_ACTIONS, ...GLUE_WRITE_ACTIONS]}));
const GLUE_ROLES = [...GLUE_WRITERS, { name: 'plan_table', handler: PLAN_TABLE_HANDLER, actions: GLUE_READ_ACTIONS }];
const ROLES_WITHOUT_GLUE = [LIST_TABLES_HANDLER, SUMMARIZE_RUN_HANDLER];
const RETAINED_GLUE_ACTIONS = ['glue:GetDatabase', 'glue:GetTables'];
const CREATE_PARTITION_INDEX = 'glue:CreatePartitionIndex';
const BATCH_WRITE_ITEM = 'dynamodb:BatchWriteItem';
const GRANTING_FORMS = [BATCH_WRITE_ITEM, 'dynamodb:Batch*', 'dynamodb:*', '*'];
const PACKED_POLICY_ID = 'PackedOverflowPolicy1';
const KEY_ARN = 'arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab';
const KEYED_ARCHIVE_NAME = 'example-keyed-archive';
const UNNAMED_ARCHIVE_ID = 'UnnamedArchive';
const UNNAMED_ARCHIVE_PATH = `TestStack/${UNNAMED_ARCHIVE_ID}`;
const KMS_KEY_ACTIONS = ['kms:GenerateDataKey', 'kms:GenerateDataKeyWithoutPlaintext', 'kms:Encrypt', 'kms:ReEncrypt*'];

let example: ExampleStackResources;

function rolesWithPackedPolicyGranting(action: string): RuntimeRoles {
    const template = Template.fromJSON({
        Resources: {
            IngestRole: { Type: 'AWS::IAM::Role', Properties: { AssumeRolePolicyDocument: { Statement: []}}},
            IngestFunction: {
                Type: SYNTHESIZED_FUNCTION,
                Properties: { Handler: INGEST_HANDLER, Role: { 'Fn::GetAtt': ['IngestRole', 'Arn']}}
            },
            [PACKED_POLICY_ID]: {
                Type: 'AWS::IAM::ManagedPolicy',
                Properties: {
                    Roles: [{ Ref: 'IngestRole' }],
                    PolicyDocument: { Version: '2012-10-17', Statement: [{ Effect: 'Allow', Action: action, Resource: '*' }]}
                }
            }
        }
    });

    return new RuntimeRoles(new CrawlioResources(template));
}

function importedArchiveWithKey(stack: Stack): IBucket {
    return Bucket.fromBucketAttributes(stack, 'KeyedArchive', {
        bucketName: KEYED_ARCHIVE_NAME,
        encryptionKey: Key.fromKeyArn(stack, 'ImportedArchiveKey', KEY_ARN)
    });
}

function createdArchiveWithGeneratedKey(stack: Stack): IBucket {
    return new Bucket(stack, 'KeyedArchive', { bucketName: KEYED_ARCHIVE_NAME, encryption: BucketEncryption.KMS });
}

function createdArchiveWithGeneratedKeyAndNoName(stack: Stack): IBucket {
    return new Bucket(stack, UNNAMED_ARCHIVE_ID, { encryption: BucketEncryption.KMS });
}

function createdArchiveWithSuppliedKey(stack: Stack): IBucket {
    return new Bucket(stack, 'KeyedArchive', {
        bucketName: KEYED_ARCHIVE_NAME,
        encryption: BucketEncryption.KMS,
        encryptionKey: new Key(stack, 'ArchiveKey')
    });
}

function importedArchiveWithoutKey(stack: Stack): IBucket {
    return Bucket.fromBucketName(stack, 'PlainArchive', ARCHIVE_BUCKET_NAME);
}

function createdArchiveWithS3ManagedEncryption(stack: Stack): IBucket {
    return new Bucket(stack, 'PlainArchive', { encryption: BucketEncryption.S3_MANAGED });
}

const KEYED_ARCHIVES: readonly ArchiveBucketCase[] = [
    { name: 'an imported bucket with a KMS key', archiveBucketIn: importedArchiveWithKey },
    { name: 'a created bucket with a generated KMS key', archiveBucketIn: createdArchiveWithGeneratedKey },
    { name: 'a created bucket with a supplied KMS key', archiveBucketIn: createdArchiveWithSuppliedKey }
];
const KEYLESS_ARCHIVES: readonly ArchiveBucketCase[] = [
    { name: 'an imported bucket without a key', archiveBucketIn: importedArchiveWithoutKey },
    { name: 'a created bucket with S3-managed encryption', archiveBucketIn: createdArchiveWithS3ManagedEncryption }
];

function stateGivenArchive(archiveBucketIn: ArchiveBucketCase['archiveBucketIn']): StateFactory {
    return (stack) => new CrawlioState(stack, 'State', { archiveBucket: archiveBucketIn(stack) });
}

function stateReachingArchive(archiveBucketIn: ArchiveBucketCase['archiveBucketIn']): StateFactory {
    return (stack) => new StateWithReplacedArchiveBucket(stack, 'State', archiveBucketIn(stack));
}

const ARCHIVE_ROUTES = [
    { route: 'an archive bucket given to CrawlioState', stateFor: stateGivenArchive },
    { route: 'an archive bucket reached through the state given to Crawlio', stateFor: stateReachingArchive }
];

function messageThrownOver(createState: StateFactory): string {
    return messageThrownBy(() => createFixtureWithState(createState));
}

beforeAll(() => {
    example = ExampleStackResources.synthesize('leastPrivilegeGrants');
});

afterAll(() => {
    example.remove();
});

describe('least privilege of the runtime roles', () => {
    describe('recognising a grant of an unneeded action', () => {
        it.each(GRANTING_FORMS)('finds %s allowed by an overflow policy of a function role', (granted) => {
            const roles = rolesWithPackedPolicyGranting(granted);

            expect(roles.functions[0].permissions.overflowPolicies.map(({ logicalId }) => logicalId)).toEqual([PACKED_POLICY_ID]);
            expect(roles.runtimeRoleNamesAllowing(BATCH_WRITE_ITEM)).toEqual([INGEST_HANDLER]);
        });
    });

    describe.each<RuntimeRoleScenario>([
        ...FIXTURE_ROLE_SCENARIOS,
        { name: 'the example stack', create: () => new RuntimeRoles(example.resources) }
    ])('in $name', ({ create }) => {
        let roles: RuntimeRoles;

        beforeAll(() => {
            roles = create();
        });

        it('inspects the five functions and the two state machines', () => {
            expect(roles.runtimeRoles).toHaveLength(7);
        });

        it.each(UNNEEDED_ACTIONS)('allows %s to no function role and to no state machine role', (action) => {
            expect(roles.runtimeRoleNamesAllowing(action)).toEqual([]);
        });
    });

    describe('in a fixture whose catalog overflows the inline policy', () => {
        it.each(STATE_USERS)('packs part of the $name role into overflow policies', ({ handler }) => {
            const roles = OVERFLOWING_ROLE_SCENARIO.create();

            expect(roles.functionHandledBy(handler).permissions.overflowPolicies.length).toBeGreaterThanOrEqual(1);
        });
    });

    describe('state table access', () => {
        let fixture: CrawlioFixture;
        let roles: RuntimeRoles;

        function dynamodbOf(handler: string): PolicyStatements {
            return roles.functionHandledBy(handler).permissions.allowed.servicing('dynamodb');
        }

        function objectsTableArn(): string {
            return fixture.canonical(fixture.state.objectsTable.tableArn);
        }

        beforeAll(() => {
            fixture = createFixture();
            roles = new RuntimeRoles(fixture.resources);
        });

        describe('the plan_table role', () => {
            it('is allowed dynamodb:GetItem and nothing else on DynamoDB', () => {
                expect(dynamodbOf(PLAN_TABLE_HANDLER).actions).toEqual(['dynamodb:GetItem']);
            });

            it('may not query the state table', () => {
                expect(dynamodbOf(PLAN_TABLE_HANDLER).granting('dynamodb:Query').size).toBe(0);
            });

            it('is granted the state table ARN only, with no index ARN and no objects table', () => {
                expect(dynamodbOf(PLAN_TABLE_HANDLER).resources).toEqual([fixture.grantsOf().stateTableArn]);
            });
        });

        describe.each(STATE_USERS)('the $name role', ({ handler }) => {
            it('is allowed get, put, update and query on DynamoDB and nothing else', () => {
                expect(dynamodbOf(handler).actions).toEqual(sortedUnique(STATE_READ_WRITE_ACTIONS));
            });

            it.each(STATE_READ_WRITE_ACTIONS)('is allowed %s on the state table, its indexes and the objects table', (action) => {
                expect(dynamodbOf(handler).resourcesByAction[action]).toEqual(fixture.stateTablesOf());
            });

            it('is granted nothing on the indexes of the objects table', () => {
                const indexesOfObjectsTable = dynamodbOf(handler).resources.filter((resource) => resource.startsWith(`${objectsTableArn()}/`));

                expect(indexesOfObjectsTable).toEqual([]);
            });
        });

        describe('the summarize_run role', () => {
            it('is allowed put on the state table only', () => {
                expect(dynamodbOf(SUMMARIZE_RUN_HANDLER).actions).toEqual(sortedUnique(STATE_RECORD_ACTIONS));
                expect(dynamodbOf(SUMMARIZE_RUN_HANDLER).resources).toEqual([fixture.grantsOf().stateTableArn]);
            });

            it('is granted dynamodb:UpdateItem on no resource', () => {
                expect(dynamodbOf(SUMMARIZE_RUN_HANDLER).granting('dynamodb:UpdateItem').resources).toEqual([]);
            });
        });

        it('keeps the list_tables role away from DynamoDB', () => {
            expect(dynamodbOf(LIST_TABLES_HANDLER).size).toBe(0);
        });
    });

    describe('Glue access', () => {
        let roles: RuntimeRoles;

        function glueActionsOf(handler: string): string[] {
            return roles.functionHandledBy(handler).permissions.allowed.servicing('glue').actions;
        }

        beforeAll(() => {
            roles = new RuntimeRoles(createFixture().resources);
        });

        describe.each(GLUE_ROLES)('the $name role', ({ handler, actions }) => {
            it('is allowed exactly the Glue actions the code calls', () => {
                expect(glueActionsOf(handler)).toEqual(sortedUnique(actions));
            });

            it.each(RETAINED_GLUE_ACTIONS)('keeps %s', (action) => {
                expect(glueActionsOf(handler)).toContain(action);
            });
        });

        describe.each(GLUE_WRITERS)('the $name role', ({ handler }) => {
            it(`keeps ${CREATE_PARTITION_INDEX}, which CreateTable needs for its inline partition indexes`, () => {
                expect(glueActionsOf(handler)).toContain(CREATE_PARTITION_INDEX);
            });
        });

        it.each(ROLES_WITHOUT_GLUE)('is allowed no Glue action to the %s role', (handler) => {
            expect(glueActionsOf(handler)).toEqual([]);
        });
    });

    describe('archive encryption', () => {
        describe.each(ARCHIVE_ROUTES)('$route', ({ stateFor }) => {
            it.each(KEYED_ARCHIVES)('fails construction for $name, naming the bucket and requiring SSE-S3', ({ archiveBucketIn }) => {
                const message = messageThrownOver(stateFor(archiveBucketIn));

                expect(message).toContain(KEYED_ARCHIVE_NAME);
                expect(message).toContain('SSE-S3');
                expect(message).toMatch(/S3[- ]managed/i);
            });

            it('names a bucket whose name is a token by its construct path, not by the token', () => {
                const message = messageThrownOver(stateFor(createdArchiveWithGeneratedKeyAndNoName));

                expect(message).toContain(UNNAMED_ARCHIVE_PATH);
                expect(message).not.toMatch(/\$\{Token/);
                expect(message).toContain('SSE-S3');
            });
        });

        describe.each(KEYLESS_ARCHIVES)('CrawlioState and Crawlio given $name', ({ archiveBucketIn }) => {
            it('construct and synthesize', () => {
                const fixture = createFixtureWithState(stateGivenArchive(archiveBucketIn));

                expect(fixture.resources.ofType(SYNTHESIZED_FUNCTION).length).toBeGreaterThan(0);
            });
        });

        it('accepts the archive bucket CrawlioState creates by default', () => {
            const fixture = createFixtureWithState((stack) => new CrawlioState(stack, 'State'));

            expect(fixture.resources.ofType(SYNTHESIZED_FUNCTION).length).toBeGreaterThan(0);
        });

        describe.each(KEYLESS_ARCHIVES)('a grant on $name added after construction', ({ archiveBucketIn }) => {
            it.each(KMS_KEY_ACTIONS)('gives no runtime role %s', (action) => {
                const fixture = createFixtureWithState(stateGivenArchive(archiveBucketIn));
                fixture.state.archiveBucket.grantPut(fixture.crawlio.ingestFunction);
                fixture.state.archiveBucket.grantReadWrite(fixture.crawlio.ingestFunction);

                expect(new RuntimeRoles(fixture.resources).runtimeRoleNamesAllowing(action)).toEqual([]);
            });
        });
    });
});
