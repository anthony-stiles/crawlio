import { Stack } from 'aws-cdk-lib';
import { EventBus } from 'aws-cdk-lib/aws-events';
import { Key } from 'aws-cdk-lib/aws-kms';
import { createFixture } from './CrawlioFixture';
import { CrawlioTestProps } from './CrawlioTestProps';
import { catalogOf } from './GlueCatalogs';
import { RuntimeRoles } from './RuntimeRoles';

export interface RuntimeRoleScenario {
    readonly name: string;
    readonly create: () => RuntimeRoles;
}

const EVENT_BUS_NAMES = ['crawlio-events', 'default'];
const KEY_ARN = 'arn:aws:kms:us-east-1:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab';
export const OVERFLOWING_CATALOG = catalogOf(10, 40, 2);

function wiredProps(stack: Stack): Partial<CrawlioTestProps> {
    return {
        eventBuses: EVENT_BUS_NAMES.map((name) => EventBus.fromEventBusName(stack, `Bus-${name}`, name)),
        dataEncryptionKeys: [Key.fromKeyArn(stack, 'ImportedKey', KEY_ARN), new Key(stack, 'StackKey')]
    };
}

export const OVERFLOWING_ROLE_SCENARIO: RuntimeRoleScenario = {
    name: 'a fixture whose catalog overflows the inline policy into packed managed policies',
    create: () => new RuntimeRoles(createFixture({ catalog: { databases: OVERFLOWING_CATALOG }}).resources)
};

export const FIXTURE_ROLE_SCENARIOS: readonly RuntimeRoleScenario[] = [
    { name: 'the default fixture', create: () => new RuntimeRoles(createFixture().resources) },
    { name: 'a fixture with event buses and encryption keys', create: () => new RuntimeRoles(createFixture(wiredProps).resources) },
    OVERFLOWING_ROLE_SCENARIO
];
