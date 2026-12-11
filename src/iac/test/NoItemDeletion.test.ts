import {
    APPLY_PARTITION_HANDLER,
    INGEST_HANDLER,
    LIST_TABLES_HANDLER,
    PLAN_TABLE_HANDLER,
    SUMMARIZE_RUN_HANDLER
} from './support/CrawlioFunctions';
import { ExampleStackResources } from './support/ExampleStackResources';
import { PolicyStatement, PolicyStatements } from './support/PolicyStatements';
import { FIXTURE_ROLE_SCENARIOS, RuntimeRoleScenario } from './support/RuntimeRoleScenarios';
import { RuntimeRoles } from './support/RuntimeRoles';

const ITEM_DELETION_ACTION = 'dynamodb:DeleteItem';
const FUNCTION_HANDLERS = [INGEST_HANDLER, LIST_TABLES_HANDLER, PLAN_TABLE_HANDLER, APPLY_PARTITION_HANDLER, SUMMARIZE_RUN_HANDLER];
const STATE_WRITING_HANDLERS = [INGEST_HANDLER, APPLY_PARTITION_HANDLER];
const RETAINED_STATE_ACTIONS = ['dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:Query', 'dynamodb:UpdateItem'];
const STATE_MACHINE_COUNT = 2;

let example: ExampleStackResources;

function statementsAllowing(action: string): PolicyStatements {
    const allow = new PolicyStatement({ Effect: 'Allow', Action: action, Resource: '*' });

    return new PolicyStatements([allow]).granting(ITEM_DELETION_ACTION);
}

const SCENARIOS: readonly RuntimeRoleScenario[] = [
    ...FIXTURE_ROLE_SCENARIOS,
    { name: 'the example stack', create: () => new RuntimeRoles(example.resources) }
];

beforeAll(() => {
    example = ExampleStackResources.synthesize('noItemDeletion');
});

afterAll(() => {
    example.remove();
});

describe('item deletion', () => {
    describe('recognising an allow of item deletion', () => {
        it.each(['dynamodb:DeleteItem', 'dynamodb:*', 'dynamodb:Delete*', 'dynamodb:DeleteI*', '*', 'DynamoDB:deleteitem'])(
            'recognises %s',
            (action) => {
                expect(statementsAllowing(action).size).toBe(1);
            }
        );

        it.each(['dynamodb:PutItem', 'dynamodb:BatchWriteItem', 'dynamodb:UpdateItem', 's3:DeleteObject'])('does not recognise %s', (action) => {
            expect(statementsAllowing(action).size).toBe(0);
        });
    });

    describe.each(SCENARIOS)('in $name', ({ create }) => {
        let roles: RuntimeRoles;

        beforeAll(() => {
            roles = create();
        });

        it('finds the five functions and the two state machines', () => {
            expect(roles.functions.map(({ name }) => name).sort()).toEqual([...FUNCTION_HANDLERS].sort());
            expect(roles.stateMachines).toHaveLength(STATE_MACHINE_COUNT);
        });

        it('allows dynamodb:DeleteItem to no role', () => {
            expect(roles.namesAllowing(ITEM_DELETION_ACTION)).toEqual([]);
        });

        it.each(FUNCTION_HANDLERS)('keeps the %s function from deleting items', (handler) => {
            const { permissions } = roles.functionHandledBy(handler);

            expect(permissions.allowed.granting(ITEM_DELETION_ACTION).actions).toEqual([]);
        });

        it('keeps both state machines from deleting items', () => {
            const deleting = roles.stateMachines.filter(({ permissions }) => permissions.allowed.granting(ITEM_DELETION_ACTION).size > 0);

            expect(deleting.map(({ name }) => name)).toEqual([]);
        });

        it.each(STATE_WRITING_HANDLERS)('leaves the %s function every dynamodb item action it uses except dynamodb:DeleteItem', (handler) => {
            const { permissions } = roles.functionHandledBy(handler);

            expect(permissions.allowed.servicing('dynamodb').actions).toEqual(RETAINED_STATE_ACTIONS);
        });
    });
});
