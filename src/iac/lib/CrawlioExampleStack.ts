import { Stack, StackProps } from 'aws-cdk-lib';
import { EventBus } from 'aws-cdk-lib/aws-events';
import { Bucket } from 'aws-cdk-lib/aws-s3';
import { Topic } from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { resolve } from 'path';
import { Crawlio } from './Crawlio';
import { CrawlioPythonCode } from './CrawlioPythonCode';
import { CrawlioState } from './CrawlioState';
import { NameSuffix } from './NameSuffix';

export const PYTHON_WORKSPACE_CONTEXT_KEY = 'crawlio:pythonWorkspace';
export const NAME_SUFFIX_CONTEXT_KEY = 'crawlio:nameSuffix';

const NAME_SUFFIX_PROP = 'nameSuffix';
const DEFAULT_PYTHON_WORKSPACE = '../..';
const LAKE_BUCKET_NAME = 'example-lake';
const LAKE_PREFIXES: readonly string[] = ['lake/inventory/', 'lake/rates/', 'lake/customers/'];
const CONFIG_BUCKET_NAME = 'example-config';
const CONFIG_KEY = 'crawlio/crawlio.config.json';
const EVENT_BUS_NAME = 'crawlio-events';
const LAKE_DATABASE = 'example_lake';
const LAKE_TABLES: readonly string[] = ['inventory', 'rates', 'customers'];

export interface CrawlioExampleStackProps extends StackProps {
    readonly nameSuffix?: string;
}

export class CrawlioExampleStack extends Stack {
    constructor(scope: Construct, id: string, props: CrawlioExampleStackProps = {}) {
        const { nameSuffix, ...stackProps } = props;
        super(scope, id, stackProps);

        const lake = Bucket.fromBucketName(this, 'ExampleLake', LAKE_BUCKET_NAME);
        const crawlio = new Crawlio(this, 'Crawlio', {
            code: CrawlioPythonCode.fromUvWorkspace(this.pythonWorkspace()),
            config: { bucket: Bucket.fromBucketName(this, 'ExampleConfig', CONFIG_BUCKET_NAME), key: CONFIG_KEY },
            state: new CrawlioState(this, 'State'),
            dataLocations: [{ bucket: lake, prefixes: LAKE_PREFIXES }],
            catalog: { databases: [{ name: this.lakeDatabase(nameSuffix), tables: LAKE_TABLES }]},
            eventBuses: [EventBus.fromEventBusName(this, 'EventBus', EVENT_BUS_NAME)],
            alarmTopic: new Topic(this, 'AlarmTopic')
        });

        for (const prefix of LAKE_PREFIXES) {
            crawlio.receiveFrom(lake, prefix);
        }
    }

    private lakeDatabase(suffixProp: string | undefined): string {
        const suffix = this.nameSuffix(suffixProp);

        return suffix === undefined ? LAKE_DATABASE : `${LAKE_DATABASE}_${suffix}`;
    }

    private nameSuffix(suffixProp: string | undefined): string | undefined {
        if (suffixProp !== undefined) {
            return new NameSuffix(NAME_SUFFIX_PROP, suffixProp).literal();
        }
        const suffixContext: unknown = this.node.tryGetContext(NAME_SUFFIX_CONTEXT_KEY);
        if (suffixContext === undefined) {
            return undefined;
        }

        return new NameSuffix(`Context "${NAME_SUFFIX_CONTEXT_KEY}"`, suffixContext).literal();
    }

    private pythonWorkspace(): string {
        const configuredWorkspace: unknown = this.node.tryGetContext(PYTHON_WORKSPACE_CONTEXT_KEY);
        if (configuredWorkspace === undefined) {
            return resolve(process.cwd(), DEFAULT_PYTHON_WORKSPACE);
        }
        if (typeof configuredWorkspace !== 'string' || configuredWorkspace.trimStart().trimEnd() === '') {
            throw new Error(`Context "${PYTHON_WORKSPACE_CONTEXT_KEY}" must be a non-empty directory path`);
        }

        return resolve(process.cwd(), configuredWorkspace);
    }
}
