import { CrawlioResources } from './CrawlioResources';
import { IndexSummary, KeyAttribute, TableName, TableSummary } from './DynamoDbContractBlock';
import { TemplateResource } from './TemplateResource';
import { asList, asObject, asText, isJsonObject, JsonObject, JsonValue, listOf } from './TemplateJson';

const TABLE_TYPE = 'AWS::DynamoDB::Table';

function enabledIn(settings: JsonValue | undefined, key: string): boolean {
    return isJsonObject(settings) && settings[key] === true;
}

function keyAttributeOf(keySchema: JsonValue | undefined, keyType: string, attributeTypes: ReadonlyMap<string, string>): KeyAttribute {
    const [key] = listOf(keySchema).map(asObject).filter((entry) => entry.KeyType === keyType);
    const name = asText(key.AttributeName);

    return { name, type: attributeTypes.get(name) ?? 'undeclared' };
}

function attributeTypesOf(table: TemplateResource): ReadonlyMap<string, string> {
    const definitions = listOf(table.properties.AttributeDefinitions).map(asObject);

    return new Map(definitions.map((definition): [string, string] => [asText(definition.AttributeName), asText(definition.AttributeType)]));
}

function indexOf(index: JsonObject, attributeTypes: ReadonlyMap<string, string>): IndexSummary {
    const projection = asObject(index.Projection);

    return {
        name: asText(index.IndexName),
        partitionKey: keyAttributeOf(index.KeySchema, 'HASH', attributeTypes),
        sortKey: keyAttributeOf(index.KeySchema, 'RANGE', attributeTypes),
        projection: asText(projection.ProjectionType),
        nonKeyAttributes: listOf(projection.NonKeyAttributes).map(asText)
    };
}

function ttlAttributeOf(table: TemplateResource): string | null {
    const { TimeToLiveSpecification: timeToLive } = table.properties;

    return enabledIn(timeToLive, 'Enabled') ? asText(asObject(timeToLive).AttributeName) : null;
}

function summaryOf(table: TemplateResource): TableSummary {
    const { properties } = table;
    const attributeTypes = attributeTypesOf(table);

    return {
        keySchema: {
            partitionKey: keyAttributeOf(properties.KeySchema, 'HASH', attributeTypes),
            sortKey: keyAttributeOf(properties.KeySchema, 'RANGE', attributeTypes)
        },
        billingMode: asText(properties.BillingMode),
        pointInTimeRecovery: enabledIn(properties.PointInTimeRecoverySpecification, 'PointInTimeRecoveryEnabled'),
        deletionProtection: properties.DeletionProtectionEnabled === true,
        sse: enabledIn(properties.SSESpecification, 'SSEEnabled'),
        ttlAttribute: ttlAttributeOf(table),
        globalSecondaryIndexes: asList(properties.GlobalSecondaryIndexes ?? [])
            .map(asObject)
            .map((index) => indexOf(index, attributeTypes))
            .sort((left, right) => left.name.localeCompare(right.name))
    };
}

export class SynthesizedTables {
    constructor(private readonly resources: CrawlioResources) {}

    summaryOf(name: TableName): TableSummary {
        return summaryOf(this.onlyTable(name));
    }

    attributeTypesOf(name: TableName): Record<string, string> {
        return Object.fromEntries([...attributeTypesOf(this.onlyTable(name))].sort(([left], [right]) => left.localeCompare(right)));
    }

    private onlyTable(name: TableName): TemplateResource {
        const hasTimeToLive = name === 'objects';
        const candidates = this.resources.ofType(TABLE_TYPE).filter((table) => ('TimeToLiveSpecification' in table.properties) === hasTimeToLive);
        if (candidates.length !== 1) {
            throw new Error(`Expected exactly one ${name} table (${hasTimeToLive ? 'with' : 'without'} a TimeToLiveSpecification) but found ${candidates.length}`);
        }

        return candidates[0];
    }
}
