import { DocumentDrift } from './support/DocumentDrift';
import { TABLE_NAMES } from './support/DynamoDbContractBlock';
import { DYNAMODB_BLOCK, IAM_BLOCK, BlockSpecification, InterfacesDocument } from './support/InterfacesDocument';
import { SynthesizedExampleApp } from './support/SynthesizedExampleApp';
import { SynthesizedIam } from './support/SynthesizedIam';
import { SynthesizedTables } from './support/SynthesizedTables';

const SYNTHESIS_TIMEOUT_MS = 120_000;

const DENIED_ACTIONS_NAMED_IN_PROSE = ['glue:BatchDeleteTable', 'glue:DeleteDatabase', 'glue:DeleteTable'];
const NEVER_GRANTED_ACTIONS_NAMED_IN_PROSE = [
    'dynamodb:BatchGetItem',
    'dynamodb:BatchWriteItem',
    'dynamodb:ConditionCheckItem',
    'glue:BatchDeleteTableVersion',
    'glue:DeleteTableVersion',
    'glue:GetTableVersions',
    'kms:GenerateDataKey'
];
const NOTIFICATION_TRUST = {
    action: 'sqs:SendMessage',
    conditions: ['ArnEquals:aws:SourceArn', 'StringEquals:aws:SourceAccount']
};

describe('interfaces.md machine-readable blocks', () => {
    let app: SynthesizedExampleApp;
    let document: InterfacesDocument;
    let iam: SynthesizedIam;
    let tables: SynthesizedTables;

    beforeAll(() => {
        app = SynthesizedExampleApp.synthesize();
        document = InterfacesDocument.read();
        iam = new SynthesizedIam(app.resources);
        tables = new SynthesizedTables(app.resources);
    }, SYNTHESIS_TIMEOUT_MS);

    afterAll(() => {
        app.remove();
    });

    function expectOnlyBlockInItsSection(specification: BlockSpecification): void {
        const { infoString, sectionNumber } = specification;
        const found = document.blocksTagged(specification).map((block) => ({
            infoString: block.infoString,
            sectionNumber: block.sectionNumber
        }));

        expect(found).toEqual([{ infoString, sectionNumber }]);
    }

    describe('section 3 block (json crawlio-iam)', () => {
        it('appears exactly once, tagged "json crawlio-iam", inside section 3', () => {
            expectOnlyBlockInItsSection(IAM_BLOCK);
        });

        it('parses as JSON with exactly the documented keys and sorted, duplicate-free action lists', () => {
            expect(() => document.iamBlock()).not.toThrow();
        });

        it('documents every crawlio Lambda function by handler and no other', () => {
            const drift = DocumentDrift.between('functions', document.iamBlock().functionNames, iam.crawlioFunctions.map(({ name }) => name));

            expect(DocumentDrift.describeAll([drift])).toEqual([]);
        });

        it('documents exactly the allowed actions of every crawlio Lambda role', () => {
            const block = document.iamBlock();
            const drifts = iam.crawlioFunctions.map(({ name, allowedActions }) => DocumentDrift.between(`allow of ${name}`, block.allowOfFunction(name), allowedActions));

            expect(DocumentDrift.describeAll(drifts)).toEqual([]);
        });

        it('documents exactly the Reconcile state machines', () => {
            const drift = DocumentDrift.between('stateMachines', document.iamBlock().stateMachineNames, iam.stateMachines.map(({ name }) => name));

            expect(DocumentDrift.describeAll([drift])).toEqual([]);
        });

        it('documents exactly the allowed actions of every state machine role', () => {
            const block = document.iamBlock();
            const drifts = iam.stateMachines.map(({ name, allowedActions }) => DocumentDrift.between(`allow of state machine ${name}`, block.allowOfStateMachine(name), allowedActions));

            expect(DocumentDrift.describeAll(drifts)).toEqual([]);
        });

        it('names the denied glue actions the contract prose lists', () => {
            const { deny } = document.iamBlock();

            expect(DENIED_ACTIONS_NAMED_IN_PROSE.filter((action) => !deny.includes(action))).toEqual([]);
        });

        it('has every crawlio Lambda role explicitly Deny exactly the documented actions', () => {
            const { deny } = document.iamBlock();
            const drifts = iam.crawlioFunctions.map(({ name, deniedActions }) => DocumentDrift.between(`deny of ${name}`, deny, deniedActions));

            expect(DocumentDrift.describeAll(drifts)).toEqual([]);
        });

        it('names the actions the contract prose says are never granted', () => {
            const { neverGranted } = document.iamBlock();

            expect(NEVER_GRANTED_ACTIONS_NAMED_IN_PROSE.filter((action) => !neverGranted.includes(action))).toEqual([]);
        });

        it('grants none of the neverGranted or denied actions in any Allow statement of the template', () => {
            const { neverGranted, deny } = document.iamBlock();
            const granted = [...neverGranted, ...deny].filter((action) => iam.allowStatements.granting(action).size > 0);

            expect(granted).toEqual([]);
        });

        it('declares the SendMessage action and both trust conditions of the notification trust', () => {
            expect(document.iamBlock().notificationTrust).toEqual(NOTIFICATION_TRUST);
        });

        it('carries every documented trust condition on every SendMessage Allow of the ingest queue', () => {
            const { action, conditions } = document.iamBlock().notificationTrust;

            expect(iam.ingestQueueAllowsGranting(action).length).toBeGreaterThan(0);
            expect(iam.describeIngestQueueAllowsLackingConditions(action, conditions)).toEqual([]);
        });
    });

    describe('section 4 block (json crawlio-dynamodb)', () => {
        it('appears exactly once, tagged "json crawlio-dynamodb", inside section 4', () => {
            expectOnlyBlockInItsSection(DYNAMODB_BLOCK);
        });

        it('parses as JSON with exactly the documented keys', () => {
            expect(() => document.dynamoDbBlock()).not.toThrow();
        });

        it.each(TABLE_NAMES)('describes the %s table exactly as synthesized', (name) => {
            expect(document.dynamoDbBlock().table(name)).toEqual(tables.summaryOf(name));
        });
    });
});
