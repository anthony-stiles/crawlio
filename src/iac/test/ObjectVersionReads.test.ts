import { Stack } from 'aws-cdk-lib';
import { EventBus, IEventBus } from 'aws-cdk-lib/aws-events';
import { IKey, Key } from 'aws-cdk-lib/aws-kms';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { CrawlioFixture, LAKE_PREFIXES, LANDING_PREFIXES, createFixture } from './support/CrawlioFixture';
import { CRAWLIO_FUNCTIONS } from './support/CrawlioFunctions';
import { PolicyStatements } from './support/PolicyStatements';
import { sortedUnique } from './support/TemplateJson';

interface RoleGrants {
    readonly roleId: string;
    readonly allowed: PolicyStatements;
}

const EVENT_BUS_NAMES = ['crawlio-events', 'crawlio-audit-events', 'default'];
const IMPORTED_KEY_ARNS = [
    'arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab',
    'arn:aws:kms:us-east-1:123456789012:key/9876fedc-ba98-7654-3210-fedcba987654'
];
const DATA_PROCESSING_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'ingest' || name === 'apply_partition');
const DATA_FREE_FUNCTIONS = CRAWLIO_FUNCTIONS.filter(({ name }) => name === 'list_tables' || name === 'plan_table');
const KEY_ACTIONS_NEVER_GRANTED = [
    'kms:GenerateDataKey',
    'kms:GenerateDataKeyWithoutPlaintext',
    'kms:GenerateDataKeyPair',
    'kms:Encrypt',
    'kms:*',
    '*'
];

function importEventBuses(stack: Stack): IEventBus[] {
    return EVENT_BUS_NAMES.map((name) => EventBus.fromEventBusName(stack, `Bus-${name}`, name));
}

function importDataEncryptionKeys(stack: Stack): IKey[] {
    return IMPORTED_KEY_ARNS.map((arn, index) => Key.fromKeyArn(stack, `ImportedKey${index}`, arn));
}

function createWiredFixture(): CrawlioFixture {
    const fixture = createFixture((stack: Stack) => ({
        eventBuses: importEventBuses(stack),
        dataEncryptionKeys: [...importDataEncryptionKeys(stack), new Key(stack, 'StackKey')],
        alarmTopic: new Topic(stack, 'AlarmTopic')
    }));
    fixture.crawlio.receiveFrom(fixture.lakeBucket, LAKE_PREFIXES[0]);
    fixture.crawlio.receiveFrom(fixture.landingBucket, LANDING_PREFIXES[0]);
    fixture.crawlio.subscribeTo(new Topic(fixture.stack, 'SourceTopic'));

    return fixture;
}

function allowedByRole(fixture: CrawlioFixture): RoleGrants[] {
    return fixture.resources
        .ofType('AWS::IAM::Role')
        .map((role) => ({ roleId: role.logicalId, allowed: fixture.resources.statementsOf(role).allowed }));
}

function roleIdOfFunction(fixture: CrawlioFixture, handler: string): string {
    return fixture.resources.roleOf(fixture.resources.functionHandledBy(handler)).logicalId;
}

const CONFIGURATIONS = [
    { name: 'a bare configuration', create: () => createFixture() },
    { name: 'a fully wired configuration', create: createWiredFixture }
];

describe('Crawlio object version reads', () => {
    describe.each(CONFIGURATIONS)('in $name', ({ create }) => {
        it.each(DATA_PROCESSING_FUNCTIONS)(
            'lets the $name function read object versions exactly where it reads data objects',
            ({ handler }) => {
                const fixture = create();

                const versionReadable = fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:GetObjectVersion');

                expect(versionReadable.resources).toEqual(sortedUnique(fixture.grantsOf().dataObjects));
            }
        );

        it.each(DATA_PROCESSING_FUNCTIONS)('keeps the $name function from reading versions of the config object or the archive', ({ handler }) => {
            const fixture = create();
            const grants = fixture.grantsOf();

            const versionReadable = fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:GetObjectVersion');

            expect(versionReadable.resources).not.toContain(grants.configObject);
            expect(versionReadable.resources).not.toContain(grants.archiveObjects);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('grants the $name function object versions on no resource that object reads do not cover', ({ handler }) => {
            const fixture = create();
            const { allowed } = fixture.resources.permissionsOfFunction(handler);

            const versionOnly = allowed
                .granting('s3:GetObjectVersion')
                .resources.filter((resource) => !allowed.granting('s3:GetObject').resources.includes(resource));

            expect(versionOnly).toEqual([]);
        });

        it.each(DATA_FREE_FUNCTIONS)('keeps the $name function from reading object versions', ({ handler }) => {
            const fixture = create();

            const versionReadable = fixture.resources.permissionsOfFunction(handler).allowed.granting('s3:GetObjectVersion');

            expect(versionReadable.size).toBe(0);
        });

        it('keeps every role other than those of the ingest and apply_partition functions from reading object versions', () => {
            const fixture = create();
            const dataProcessingRoles = DATA_PROCESSING_FUNCTIONS.map(({ handler }) => roleIdOfFunction(fixture, handler));

            const readingRoles = allowedByRole(fixture)
                .filter(({ allowed }) => allowed.granting('s3:GetObjectVersion').size > 0)
                .map(({ roleId }) => roleId);

            expect(readingRoles.sort()).toEqual(dataProcessingRoles.sort());
        });

        it('keeps both state machine roles from reading object versions', () => {
            const fixture = create();
            const { reconcileTableStateMachine, reconcileAllStateMachine } = fixture.crawlio;

            const stateMachineRoles = [reconcileTableStateMachine, reconcileAllStateMachine].map((machine) =>
                fixture.resources.roleOf(fixture.resourceFor(machine.stateMachineArn))
            );

            for (const role of stateMachineRoles) {
                expect(fixture.resources.statementsOf(role).allowed.granting('s3:GetObjectVersion').size).toBe(0);
            }
        });
    });

    describe('data encryption keys', () => {
        it.each(KEY_ACTIONS_NEVER_GRANTED)('grants %s to no role', (action) => {
            const fixture = createWiredFixture();

            const grantingRoles = allowedByRole(fixture)
                .filter(({ allowed }) => allowed.granting(action).size > 0)
                .map(({ roleId }) => roleId);

            expect(grantingRoles).toEqual([]);
        });

        it('names no wildcard action among the key actions or anywhere else in any role', () => {
            const fixture = createWiredFixture();

            const wildcardActions = allowedByRole(fixture)
                .flatMap(({ allowed }) => allowed.actions)
                .filter((action) => action === '*' || (action.startsWith('kms:') && action.includes('*')));

            expect(wildcardActions).toEqual([]);
        });

        it('grants no key action beyond decrypting to any role', () => {
            const fixture = createWiredFixture();

            const otherKeyActions = allowedByRole(fixture)
                .flatMap(({ allowed }) => allowed.servicing('kms').actions)
                .filter((action) => action !== 'kms:Decrypt');

            expect(otherKeyActions).toEqual([]);
        });

        it.each(DATA_PROCESSING_FUNCTIONS)('still lets the $name function decrypt with exactly the data encryption keys', ({ handler }) => {
            const fixture = createWiredFixture();

            const keyGrants = fixture.resources.permissionsOfFunction(handler).allowed.servicing('kms');

            expect(keyGrants.actions).toEqual(['kms:Decrypt']);
            expect(keyGrants.resources).toEqual(sortedUnique(fixture.grantsOf().dataEncryptionKeys));
        });
    });
});
