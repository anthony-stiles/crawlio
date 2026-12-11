import { ArnFormat, Stack } from 'aws-cdk-lib';
import { Effect, PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { Construct } from 'constructs';
import { CrawlioCatalogDatabase } from './CrawlioProps';

const EVERY_TABLE = '*';
const READ_ACTIONS = ['glue:GetDatabase', 'glue:GetTable', 'glue:GetTables', 'glue:GetPartitions', 'glue:BatchGetPartition'];
const WRITE_ACTIONS = [
    'glue:CreateTable',
    'glue:UpdateTable',
    'glue:BatchCreatePartition',
    'glue:BatchDeletePartition',
    'glue:CreatePartitionIndex'
];
const DENIED_ACTIONS = ['glue:DeleteTable', 'glue:BatchDeleteTable', 'glue:DeleteDatabase'];

export class GlueCatalogPermissions {
    private readonly stack: Stack;

    constructor(
        scope: Construct,
        private readonly databases: readonly CrawlioCatalogDatabase[]
    ) {
        this.stack = Stack.of(scope);
    }

    allowRead(): PolicyStatement {
        return this.allowOnCatalogScope(READ_ACTIONS);
    }

    allowReadWrite(): PolicyStatement {
        return this.allowOnCatalogScope([...READ_ACTIONS, ...WRITE_ACTIONS]);
    }

    denyDeletion(): PolicyStatement {
        return new PolicyStatement({
            effect: Effect.DENY,
            actions: DENIED_ACTIONS,
            resources: ['*']
        });
    }

    private allowOnCatalogScope(actions: string[]): PolicyStatement {
        return new PolicyStatement({
            actions,
            resources: [this.catalogArn(), ...this.databases.flatMap((database) => this.databaseAndTablesArns(database))]
        });
    }

    private databaseAndTablesArns({ name, tables = [], exclusive = false }: CrawlioCatalogDatabase): string[] {
        const tableNames = exclusive ? [EVERY_TABLE] : tables;

        return [this.arn('database', name), ...tableNames.map((table) => this.arn('table', `${name}/${table}`))];
    }

    private catalogArn(): string {
        return this.stack.formatArn({ service: 'glue', resource: 'catalog' });
    }

    private arn(resource: string, resourceName: string): string {
        const arnFormat = ArnFormat.SLASH_RESOURCE_NAME;

        return this.stack.formatArn({ service: 'glue', resource, resourceName, arnFormat });
    }
}
