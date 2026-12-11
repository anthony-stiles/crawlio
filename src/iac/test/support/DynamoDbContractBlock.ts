import { BlockObject } from './BlockObject';

export interface KeyAttribute {
    readonly name: string;
    readonly type: string;
}

export interface IndexSummary {
    readonly name: string;
    readonly partitionKey: KeyAttribute;
    readonly sortKey: KeyAttribute;
    readonly projection: string;
    readonly nonKeyAttributes: readonly string[];
}

export interface TableSummary {
    readonly keySchema: { readonly partitionKey: KeyAttribute; readonly sortKey: KeyAttribute };
    readonly billingMode: string;
    readonly pointInTimeRecovery: boolean;
    readonly deletionProtection: boolean;
    readonly sse: boolean;
    readonly ttlAttribute: string | null;
    readonly globalSecondaryIndexes: readonly IndexSummary[];
}

export const TABLE_NAMES = ['state', 'objects'] as const;
export type TableName = (typeof TABLE_NAMES)[number];

const BLOCK_NAME = 'crawlio-dynamodb block';
const TABLE_KEYS = ['keySchema', 'billingMode', 'pointInTimeRecovery', 'deletionProtection', 'sse', 'ttlAttribute', 'globalSecondaryIndexes'];
const INDEX_KEYS = ['name', 'partitionKey', 'sortKey', 'projection'];
const INCLUDE_PROJECTION = 'INCLUDE';

function keyAttributeOf(owner: BlockObject, key: string): KeyAttribute {
    const attribute = owner.object(key).requireOnlyKeys(['name', 'type']);

    return { name: attribute.text('name'), type: attribute.text('type') };
}

function indexOf(index: BlockObject): IndexSummary {
    const projection = index.text('projection');
    const isInclude = projection === INCLUDE_PROJECTION;
    index.requireOnlyKeys(isInclude ? [...INDEX_KEYS, 'nonKeyAttributes'] : INDEX_KEYS);

    return {
        name: index.text('name'),
        partitionKey: keyAttributeOf(index, 'partitionKey'),
        sortKey: keyAttributeOf(index, 'sortKey'),
        projection,
        nonKeyAttributes: isInclude ? index.texts('nonKeyAttributes') : []
    };
}

function tableOf(table: BlockObject): TableSummary {
    table.requireOnlyKeys(TABLE_KEYS);
    const keySchema = table.object('keySchema').requireOnlyKeys(['partitionKey', 'sortKey']);

    return {
        keySchema: { partitionKey: keyAttributeOf(keySchema, 'partitionKey'), sortKey: keyAttributeOf(keySchema, 'sortKey') },
        billingMode: table.text('billingMode'),
        pointInTimeRecovery: table.flag('pointInTimeRecovery'),
        deletionProtection: table.flag('deletionProtection'),
        sse: table.flag('sse'),
        ttlAttribute: table.textOrNull('ttlAttribute'),
        globalSecondaryIndexes: table.objects('globalSecondaryIndexes').map(indexOf)
    };
}

export class DynamoDbContractBlock {
    static parse(content: string): DynamoDbContractBlock {
        const block = BlockObject.parse(content, BLOCK_NAME).requireOnlyKeys(['tables']);
        const tables = block.object('tables').requireOnlyKeys(TABLE_NAMES);

        return new DynamoDbContractBlock({ state: tableOf(tables.object('state')), objects: tableOf(tables.object('objects')) });
    }

    private constructor(private readonly tables: Readonly<Record<TableName, TableSummary>>) {}

    table(name: TableName): TableSummary {
        return this.tables[name];
    }
}
