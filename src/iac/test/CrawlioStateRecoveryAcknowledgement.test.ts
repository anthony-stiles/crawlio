import { RemovalPolicy, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { CrawlioState, CrawlioStateProps } from '../lib';
import { CrawlioResources } from './support/CrawlioResources';
import { ScratchApps } from './support/ScratchApps';
import { JsonObject } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';

type Protection = 'pointInTimeRecovery' | 'deletionProtection';

interface UnacknowledgedLoss {
    readonly description: string;
    readonly props: CrawlioStateProps;
    readonly turnedOff: readonly Protection[];
}

interface HarmlessAcknowledgement {
    readonly description: string;
    readonly props: CrawlioStateProps;
}

const DYNAMODB_TABLE = 'AWS::DynamoDB::Table';
const S3_BUCKET = 'AWS::S3::Bucket';
const PROTECTIONS: readonly Protection[] = ['pointInTimeRecovery', 'deletionProtection'];
const PROTECTION_PROPERTIES = ['PointInTimeRecoverySpecification', 'DeletionProtectionEnabled'];

const UNACKNOWLEDGED_LOSSES: readonly UnacknowledgedLoss[] = [
    { description: 'pointInTimeRecovery false', props: { pointInTimeRecovery: false }, turnedOff: ['pointInTimeRecovery']},
    { description: 'deletionProtection false', props: { deletionProtection: false }, turnedOff: ['deletionProtection']},
    {
        description: 'pointInTimeRecovery false and deletionProtection false',
        props: { pointInTimeRecovery: false, deletionProtection: false },
        turnedOff: ['pointInTimeRecovery', 'deletionProtection']
    },
    {
        description: 'RETAIN and pointInTimeRecovery false',
        props: { removalPolicy: RemovalPolicy.RETAIN, pointInTimeRecovery: false },
        turnedOff: ['pointInTimeRecovery']
    },
    {
        description: 'RETAIN and deletionProtection false',
        props: { removalPolicy: RemovalPolicy.RETAIN, deletionProtection: false },
        turnedOff: ['deletionProtection']
    },
    {
        description: 'DESTROY with deletionProtection left at its default',
        props: { removalPolicy: RemovalPolicy.DESTROY },
        turnedOff: ['deletionProtection']
    },
    {
        description: 'DESTROY and deletionProtection false',
        props: { removalPolicy: RemovalPolicy.DESTROY, deletionProtection: false },
        turnedOff: ['deletionProtection']
    },
    {
        description: 'DESTROY and pointInTimeRecovery false',
        props: { removalPolicy: RemovalPolicy.DESTROY, pointInTimeRecovery: false },
        turnedOff: ['pointInTimeRecovery', 'deletionProtection']
    }
];

const HARMLESS_ACKNOWLEDGEMENTS: readonly HarmlessAcknowledgement[] = [
    { description: 'by default', props: {}},
    { description: 'with RETAIN', props: { removalPolicy: RemovalPolicy.RETAIN }},
    { description: 'with pointInTimeRecovery true', props: { pointInTimeRecovery: true }},
    { description: 'with deletionProtection true', props: { deletionProtection: true }},
    { description: 'with both protections stated as true', props: { pointInTimeRecovery: true, deletionProtection: true }},
    {
        description: 'with RETAIN and both protections stated as true',
        props: { removalPolicy: RemovalPolicy.RETAIN, pointInTimeRecovery: true, deletionProtection: true }
    }
];

const REMOVAL_TARGETS = [
    { name: 'tables', type: DYNAMODB_TABLE, count: 2 },
    { name: 'archive bucket', type: S3_BUCKET, count: 1 }
];

function protectionsNamedIn(message: string): Protection[] {
    return PROTECTIONS.filter((protection) => message.includes(protection));
}

describe('CrawlioState recovery acknowledgement', () => {
    let apps: ScratchApps;

    beforeAll(() => {
        apps = ScratchApps.create('crawlioStateRecoveryAcknowledgement');
    });

    afterAll(() => {
        apps.remove();
    });

    function synthesize(props: CrawlioStateProps = {}, withSuppliedArchive = false): Template {
        const stack = new Stack(apps.newApp(), 'TestStack');
        const archiveBucket = withSuppliedArchive ? Bucket.fromBucketName(stack, 'ExistingArchive', 'example-archive') : undefined;
        new CrawlioState(stack, 'State', archiveBucket === undefined ? props : { ...props, archiveBucket });

        return Template.fromStack(stack);
    }

    function policiesOf(props: CrawlioStateProps, type: string): unknown[] {
        return Object.values(synthesize(props).findResources(type)).map(({ DeletionPolicy, UpdateReplacePolicy }) => [
            DeletionPolicy,
            UpdateReplacePolicy
        ]);
    }

    function tablesWithoutProtections(props: CrawlioStateProps): JsonObject[] {
        return new CrawlioResources(synthesize(props)).ofType(DYNAMODB_TABLE).map(({ logicalId, properties }) => ({
            logicalId,
            ...Object.fromEntries(Object.entries(properties).filter(([name]) => !PROTECTION_PROPERTIES.includes(name)))
        }));
    }

    describe.each(UNACKNOWLEDGED_LOSSES)('with $description', ({ props, turnedOff }) => {
        it('is rejected when acknowledgeRecoveryLoss is left out', () => {
            expect(() => synthesize(props)).toThrow();
        });

        it('is rejected when acknowledgeRecoveryLoss is false', () => {
            expect(() => synthesize({ ...props, acknowledgeRecoveryLoss: false })).toThrow();
        });

        it('is rejected with an archive bucket supplied by the caller', () => {
            expect(() => synthesize(props, true)).toThrow();
        });

        it('names acknowledgeRecoveryLoss in the message', () => {
            expect(messageThrownBy(() => synthesize(props))).toContain('acknowledgeRecoveryLoss');
        });

        it('names exactly the protections that are off', () => {
            expect(protectionsNamedIn(messageThrownBy(() => synthesize(props)))).toEqual(turnedOff);
        });

        it('says the tables could not be recovered', () => {
            expect(messageThrownBy(() => synthesize(props))).toMatch(/not be recovered/i);
        });
    });

    describe('acknowledging while both protections stay on', () => {
        it.each(HARMLESS_ACKNOWLEDGEMENTS)('changes nothing $description', ({ props }) => {
            const acknowledged = synthesize({ ...props, acknowledgeRecoveryLoss: true });

            expect(acknowledged.toJSON()).toEqual(synthesize(props).toJSON());
        });

        it('changes nothing with an archive bucket supplied by the caller', () => {
            const acknowledged = synthesize({ acknowledgeRecoveryLoss: true }, true);

            expect(acknowledged.toJSON()).toEqual(synthesize({}, true).toJSON());
        });

        it('is still accepted when acknowledgeRecoveryLoss is false', () => {
            expect(() => synthesize({ acknowledgeRecoveryLoss: false })).not.toThrow();
        });
    });

    describe('effective protections', () => {
        it('are on when the props state them as undefined', () => {
            expect(() => synthesize({ pointInTimeRecovery: undefined, deletionProtection: undefined })).not.toThrow();
        });

        it('leave RETAIN alone without an acknowledgement', () => {
            expect(() => synthesize({ removalPolicy: RemovalPolicy.RETAIN })).not.toThrow();
        });
    });

    describe('deletionProtection true together with DESTROY', () => {
        it('stays a contradiction even when recovery loss is acknowledged', () => {
            const message = messageThrownBy(() =>
                synthesize({ removalPolicy: RemovalPolicy.DESTROY, deletionProtection: true, acknowledgeRecoveryLoss: true })
            );

            expect(message).toContain('contradicts');
            expect(message).toContain('deletionProtection');
            expect(message).toContain('removalPolicy');
        });

        it('is reported before an unacknowledged loss of point-in-time recovery', () => {
            const message = messageThrownBy(() =>
                synthesize({ removalPolicy: RemovalPolicy.DESTROY, deletionProtection: true, pointInTimeRecovery: false })
            );

            expect(message).toContain('contradicts');
        });
    });

    describe('removal policy with acknowledged recovery loss', () => {
        it.each(REMOVAL_TARGETS)('deletes and replaces the $name with the stack when set to DESTROY', ({ type, count }) => {
            const props: CrawlioStateProps = { removalPolicy: RemovalPolicy.DESTROY, acknowledgeRecoveryLoss: true };

            expect(policiesOf(props, type)).toEqual(Array.from({ length: count }, () => ['Delete', 'Delete']));
        });

        it.each(REMOVAL_TARGETS)('retains and keeps the $name on replacement when set to RETAIN with both protections off', ({ type, count }) => {
            const props: CrawlioStateProps = {
                removalPolicy: RemovalPolicy.RETAIN,
                pointInTimeRecovery: false,
                deletionProtection: false,
                acknowledgeRecoveryLoss: true
            };

            expect(policiesOf(props, type)).toEqual(Array.from({ length: count }, () => ['Retain', 'Retain']));
        });

        it.each(REMOVAL_TARGETS)('still retains the $name when only point-in-time recovery is turned off', ({ type, count }) => {
            const props: CrawlioStateProps = { pointInTimeRecovery: false, acknowledgeRecoveryLoss: true };

            expect(policiesOf(props, type)).toEqual(Array.from({ length: count }, () => ['Retain', 'Retain']));
        });
    });

    describe('tables with both protections off', () => {
        it('differ from the default tables in their protections only', () => {
            const unprotected: CrawlioStateProps = { pointInTimeRecovery: false, deletionProtection: false, acknowledgeRecoveryLoss: true };

            expect(tablesWithoutProtections(unprotected)).toEqual(tablesWithoutProtections({}));
        });
    });
});
