import { BlockObject } from './BlockObject';

export interface NotificationTrust {
    readonly action: string;
    readonly conditions: readonly string[];
}

const BLOCK_NAME = 'crawlio-iam block';
const ALLOW_KEYS = ['allow'];

function allowListsOf(principals: BlockObject): ReadonlyMap<string, readonly string[]> {
    return new Map(
        principals.memberNames().map((name): [string, readonly string[]] => [name, principals.object(name).requireOnlyKeys(ALLOW_KEYS).sortedUniqueTexts('allow')])
    );
}

export class IamContractBlock {
    static parse(content: string): IamContractBlock {
        const block = BlockObject.parse(content, BLOCK_NAME).requireOnlyKeys(['deny', 'neverGranted', 'functions', 'stateMachines', 'notificationTrust']);
        const trust = block.object('notificationTrust').requireOnlyKeys(['action', 'conditions']);

        return new IamContractBlock(
            block.sortedUniqueTexts('deny'),
            block.sortedUniqueTexts('neverGranted'),
            allowListsOf(block.object('functions')),
            allowListsOf(block.object('stateMachines')),
            { action: trust.text('action'), conditions: trust.sortedUniqueTexts('conditions') }
        );
    }

    private constructor(
        readonly deny: readonly string[],
        readonly neverGranted: readonly string[],
        private readonly functionAllows: ReadonlyMap<string, readonly string[]>,
        private readonly stateMachineAllows: ReadonlyMap<string, readonly string[]>,
        readonly notificationTrust: NotificationTrust
    ) {}

    get functionNames(): string[] {
        return [...this.functionAllows.keys()].sort();
    }

    get stateMachineNames(): string[] {
        return [...this.stateMachineAllows.keys()].sort();
    }

    allowOfFunction(name: string): readonly string[] {
        return this.functionAllows.get(name) ?? [];
    }

    allowOfStateMachine(name: string): readonly string[] {
        return this.stateMachineAllows.get(name) ?? [];
    }
}
