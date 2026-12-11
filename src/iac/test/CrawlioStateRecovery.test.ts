import { RemovalPolicy, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState, CrawlioStateProps } from '../lib';
import { CrawlioResources } from './support/CrawlioResources';
import { ScratchApps } from './support/ScratchApps';
import { isJsonObject, JsonObject } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

type TableName = 'state' | 'objects';

interface RecoveryScenario {
    readonly description: string;
    readonly props: CrawlioStateProps;
    readonly pointInTimeRecovery: boolean;
    readonly deletionProtection: boolean;
}

const TABLE_NAMES: readonly TableName[] = ['state', 'objects'];
const DYNAMODB_TABLE = 'AWS::DynamoDB::Table';
const S3_BUCKET = 'AWS::S3::Bucket';

const RECOVERY_SCENARIOS: readonly RecoveryScenario[] = [
    { description: 'by default', props: {}, pointInTimeRecovery: true, deletionProtection: true },
    { description: 'with RETAIN', props: { removalPolicy: RemovalPolicy.RETAIN }, pointInTimeRecovery: true, deletionProtection: true },
    {
        description: 'with DESTROY',
        props: { removalPolicy: RemovalPolicy.DESTROY, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: true,
        deletionProtection: false
    },
    { description: 'with pointInTimeRecovery true', props: { pointInTimeRecovery: true }, pointInTimeRecovery: true, deletionProtection: true },
    {
        description: 'with pointInTimeRecovery false',
        props: { pointInTimeRecovery: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: false,
        deletionProtection: true
    },
    { description: 'with deletionProtection true', props: { deletionProtection: true }, pointInTimeRecovery: true, deletionProtection: true },
    {
        description: 'with deletionProtection false',
        props: { deletionProtection: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: true,
        deletionProtection: false
    },
    {
        description: 'with RETAIN and deletionProtection true',
        props: { removalPolicy: RemovalPolicy.RETAIN, deletionProtection: true },
        pointInTimeRecovery: true,
        deletionProtection: true
    },
    {
        description: 'with RETAIN and deletionProtection false',
        props: { removalPolicy: RemovalPolicy.RETAIN, deletionProtection: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: true,
        deletionProtection: false
    },
    {
        description: 'with DESTROY and deletionProtection false',
        props: { removalPolicy: RemovalPolicy.DESTROY, deletionProtection: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: true,
        deletionProtection: false
    },
    {
        description: 'with DESTROY and pointInTimeRecovery false',
        props: { removalPolicy: RemovalPolicy.DESTROY, pointInTimeRecovery: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: false,
        deletionProtection: false
    },
    {
        description: 'with RETAIN and pointInTimeRecovery false',
        props: { removalPolicy: RemovalPolicy.RETAIN, pointInTimeRecovery: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: false,
        deletionProtection: true
    },
    {
        description: 'with pointInTimeRecovery false and deletionProtection false',
        props: { pointInTimeRecovery: false, deletionProtection: false, acknowledgeRecoveryLoss: true },
        pointInTimeRecovery: false,
        deletionProtection: false
    }
];

function tablePropertiesOf(template: Template, tableName: TableName): JsonObject {
    const tables = new CrawlioResources(template).ofType(DYNAMODB_TABLE);
    const [table] = tables.filter(({ properties }) => ('TimeToLiveSpecification' in properties) === (tableName === 'objects'));

    return table.properties;
}

function isPointInTimeRecoveryEnabled(properties: JsonObject): boolean {
    const specification = properties.PointInTimeRecoverySpecification;

    return isJsonObject(specification) && specification.PointInTimeRecoveryEnabled === true;
}

function isDeletionProtected(properties: JsonObject): boolean {
    return properties.DeletionProtectionEnabled === true;
}

function protectionsOf(properties: JsonObject): { pointInTimeRecovery: boolean; deletionProtection: boolean } {
    return { pointInTimeRecovery: isPointInTimeRecoveryEnabled(properties), deletionProtection: isDeletionProtected(properties) };
}

function existingArchive(stack: Stack): IBucket {
    return Bucket.fromBucketName(stack, 'ExistingArchive', 'example-archive');
}

describe('CrawlioState recovery defaults', () => {
    let apps: ScratchApps;

    beforeAll(() => {
        apps = ScratchApps.create('crawlioStateRecovery');
    });

    afterAll(() => {
        apps.remove();
    });

    function synthesize(props: CrawlioStateProps = {}, archiveBucketOf?: (stack: Stack) => IBucket): Template {
        const stack = new Stack(apps.newApp(), 'TestStack');
        new CrawlioState(stack, 'State', archiveBucketOf === undefined ? props : { ...props, archiveBucket: archiveBucketOf(stack) });

        return Template.fromStack(stack);
    }

    function archiveBucketsOf(props: CrawlioStateProps): object[] {
        return Object.values(synthesize(props).findResources(S3_BUCKET));
    }

    describe.each(TABLE_NAMES)('the %s table', (tableName) => {
        it.each(RECOVERY_SCENARIOS)('$description has point-in-time recovery $pointInTimeRecovery and deletion protection $deletionProtection', (scenario) => {
            const properties = tablePropertiesOf(synthesize(scenario.props), tableName);

            expect(protectionsOf(properties)).toEqual({
                pointInTimeRecovery: scenario.pointInTimeRecovery,
                deletionProtection: scenario.deletionProtection
            });
        });

        it('declares recovery as a point-in-time recovery specification by default', () => {
            const properties = tablePropertiesOf(synthesize(), tableName);

            expect(properties).toMatchObject({
                PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
                DeletionProtectionEnabled: true
            });
        });

        it('keeps both protections when the archive bucket is supplied', () => {
            const properties = tablePropertiesOf(synthesize({}, existingArchive), tableName);

            expect(protectionsOf(properties)).toEqual({ pointInTimeRecovery: true, deletionProtection: true });
        });
    });

    describe('deletion protection together with DESTROY', () => {
        it('rejects an explicit deletionProtection true naming both props', () => {
            const message = messageThrownBy(() => synthesize({ removalPolicy: RemovalPolicy.DESTROY, deletionProtection: true }));

            expect(message).toContain('deletionProtection');
            expect(message).toContain('removalPolicy');
        });

        it('rejects it with a supplied archive bucket too', () => {
            const message = messageThrownBy(() => synthesize({ removalPolicy: RemovalPolicy.DESTROY, deletionProtection: true }, existingArchive));

            expect(message).toContain('deletionProtection');
            expect(message).toContain('removalPolicy');
        });

        it('rejects it even when point-in-time recovery is off', () => {
            const message = messageThrownBy(() =>
                synthesize({ removalPolicy: RemovalPolicy.DESTROY, deletionProtection: true, pointInTimeRecovery: false })
            );

            expect(message).toContain('deletionProtection');
        });
    });

    describe('the archive bucket', () => {
        it('is the same whatever the recovery props say', () => {
            const byDefault = archiveBucketsOf({});

            const withoutRecovery = archiveBucketsOf({ pointInTimeRecovery: false, deletionProtection: false, acknowledgeRecoveryLoss: true });

            expect(byDefault).toHaveLength(1);
            expect(withoutRecovery).toEqual(byDefault);
        });

        it('is still created next to both tables', () => {
            const template = synthesize({ pointInTimeRecovery: false, deletionProtection: true, acknowledgeRecoveryLoss: true });

            template.resourceCountIs(S3_BUCKET, 1);
            template.resourceCountIs(DYNAMODB_TABLE, 2);
        });
    });
});
