import { App, Environment, Stack, StackProps } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { Code } from 'aws-cdk-lib/aws-lambda';
import { Bucket, IBucket } from 'aws-cdk-lib/aws-s3';
import { IStateMachine } from 'aws-cdk-lib/aws-stepfunctions';
import { Crawlio, CrawlioCatalogDatabase, CrawlioState } from '../../lib';
import { CrawlioResources } from './CrawlioResources';
import { CrawlioTestProps } from './CrawlioTestProps';
import { RuntimeGrants } from './RuntimeGrants';
import { StateMachineDefinition } from './StateMachineDefinition';
import { TemplateResource } from './TemplateResource';
import { canonicalForm, JsonValue, sortedUnique } from './TemplateJson';

export const CONFIG_BUCKET_NAME = 'example-config';
export const CONFIG_KEY = 'crawlio/config.json';
export const ARCHIVE_BUCKET_NAME = 'example-archive';
export const LAKE_BUCKET_NAME = 'example-lake';
export const LAKE_PREFIXES = ['lake/inventory/', 'lake/rates/'];
export const LANDING_BUCKET_NAME = 'example-landing';
export const LANDING_PREFIXES = ['landing/'];
export const DATABASES: readonly CrawlioCatalogDatabase[] = [
    { name: 'example_lake', tables: ['inventory', 'rates']},
    { name: 'example_lake_shadow', exclusive: true }
];

const INLINE_HANDLER_SOURCE = 'def handler(event, context):\n    return event\n';

export type FixtureOverrides = Partial<CrawlioTestProps> | ((stack: Stack) => Partial<CrawlioTestProps>);
export type StateFactory = (stack: Stack) => CrawlioState;

function createStateOverSuppliedArchive(stack: Stack): CrawlioState {
    const archiveBucket = Bucket.fromBucketName(stack, 'ArchiveBucket', ARCHIVE_BUCKET_NAME);

    return new CrawlioState(stack, 'State', { archiveBucket });
}

export class CrawlioFixture {
    readonly stack: Stack;
    readonly configBucket: IBucket;
    readonly archiveBucket: IBucket;
    readonly lakeBucket: IBucket;
    readonly landingBucket: IBucket;
    readonly state: CrawlioState;
    readonly crawlio: Crawlio;
    private readonly propsByCrawlio = new Map<Crawlio, CrawlioTestProps>();
    private synthesizedTemplate?: Template;
    private inspectedResources?: CrawlioResources;

    constructor(
        overrides: FixtureOverrides = {},
        app: App = new App(),
        createState: StateFactory = createStateOverSuppliedArchive,
        stackProps: StackProps = {}
    ) {
        this.stack = new Stack(app, 'TestStack', stackProps);
        this.configBucket = Bucket.fromBucketName(this.stack, 'ConfigBucket', CONFIG_BUCKET_NAME);
        this.lakeBucket = Bucket.fromBucketName(this.stack, 'LakeBucket', LAKE_BUCKET_NAME);
        this.landingBucket = Bucket.fromBucketName(this.stack, 'LandingBucket', LANDING_BUCKET_NAME);
        this.state = createState(this.stack);
        this.archiveBucket = this.state.archiveBucket;
        this.crawlio = this.addCrawlio('Crawlio', overrides);
    }

    addCrawlio(id: string, overrides: FixtureOverrides = {}): Crawlio {
        const props: CrawlioTestProps = {
            code: Code.fromInline(INLINE_HANDLER_SOURCE),
            config: { bucket: this.configBucket, key: CONFIG_KEY },
            state: this.state,
            dataLocations: [
                { bucket: this.lakeBucket, prefixes: LAKE_PREFIXES },
                { bucket: this.landingBucket, prefixes: LANDING_PREFIXES }
            ],
            catalog: { databases: DATABASES },
            ...(typeof overrides === 'function' ? overrides(this.stack) : overrides)
        };
        const crawlio = new Crawlio(this.stack, id, props);
        this.propsByCrawlio.set(crawlio, props);

        return crawlio;
    }

    grantsOf(crawlio: Crawlio = this.crawlio): RuntimeGrants {
        const props = this.propsByCrawlio.get(crawlio);
        if (props === undefined) {
            throw new Error('The crawlio was not created by this fixture');
        }

        return new RuntimeGrants(this.stack, props, crawlio.ingestQueue.queueArn);
    }

    get template(): Template {
        this.synthesizedTemplate ??= Template.fromStack(this.stack);

        return this.synthesizedTemplate;
    }

    get resources(): CrawlioResources {
        this.inspectedResources ??= new CrawlioResources(this.template);

        return this.inspectedResources;
    }

    reference(token: string): JsonValue {
        return this.stack.resolve(token);
    }

    stateTablesOf(state: CrawlioState = this.state): string[] {
        const { stateTable, objectsTable } = state;

        return sortedUnique([
            this.canonical(stateTable.tableArn),
            this.canonical(`${stateTable.tableArn}/index/*`),
            this.canonical(objectsTable.tableArn)
        ]);
    }

    canonical(token: string): string {
        return canonicalForm(this.reference(token));
    }

    resourceFor(token: string): TemplateResource {
        return this.resources.referencedBy(this.reference(token));
    }

    definitionOf(stateMachine: IStateMachine): StateMachineDefinition {
        return this.resources.definitionOf(this.resourceFor(stateMachine.stateMachineArn));
    }
}

export function createFixture(overrides: FixtureOverrides = {}, app: App = new App()): CrawlioFixture {
    return new CrawlioFixture(overrides, app);
}

export function createFixtureWithState(createState: StateFactory, overrides: FixtureOverrides = {}): CrawlioFixture {
    return new CrawlioFixture(overrides, new App(), createState);
}

export function createFixtureInEnvironment(env: Environment, overrides: FixtureOverrides = {}): CrawlioFixture {
    return new CrawlioFixture(overrides, new App(), createStateOverSuppliedArchive, { env });
}
