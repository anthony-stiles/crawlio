import { App, Aws, CfnParameter, Lazy, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { CrawlioExampleStack, CrawlioExampleStackProps, NAME_SUFFIX_CONTEXT_KEY, PYTHON_WORKSPACE_CONTEXT_KEY } from '../lib/CrawlioExampleStack';
import { INGEST_HANDLER } from './support/CrawlioFunctions';
import { CrawlioResources } from './support/CrawlioResources';
import { BUNDLING_SKIPPED_CONTEXT } from './support/LambdaAssetSynthesis';
import { ScratchApps } from './support/ScratchApps';
import { sortedUnique } from './support/TemplateJson';
import { messageThrownBy } from './support/ThrownMessage';
import { UvWorkspaceFixture } from './support/UvWorkspaceFixture';

interface SuffixChannel {
    readonly description: string;
    readonly reference: RegExp | string;
    readonly supply: (suffix: string) => { readonly props?: CrawlioExampleStackProps; readonly context: Record<string, unknown> };
}

const DATABASE = 'example_lake';
const UNSUFFIXED_DATABASE_ARN = /(?:database|table)\/example_lake(?!_dev)/;
const GLUE_DATABASE_NAME = /:(?:database|table)\/([^/]+)/;

const SUFFIX_CHANNELS: readonly SuffixChannel[] = [
    {
        description: 'the nameSuffix prop',
        reference: /(?<!crawlio:)nameSuffix/,
        supply: (suffix) => ({ props: { nameSuffix: suffix }, context: {}})
    },
    {
        description: 'the crawlio:nameSuffix context',
        reference: NAME_SUFFIX_CONTEXT_KEY,
        supply: (suffix) => ({ context: { [NAME_SUFFIX_CONTEXT_KEY]: suffix }})
    }
];

const VALID_SUFFIXES = ['dev', 'test', 'dev_1', 'a', '0', '_', '9_z', 'a'.repeat(32)];

const INVALID_SUFFIXES: readonly (readonly [string, string])[] = [
    ['an empty string', ''],
    ['an uppercase letter', 'Dev'],
    ['a hyphen', 'dev-1'],
    ['a space', 'dev 1'],
    ['a leading space', ' dev'],
    ['a trailing newline', 'dev\n'],
    ['an IAM pattern character', 'dev*'],
    ['an accented letter', 'd\u00e9v'],
    ['a Cyrillic lookalike letter', 'd\u0435v'],
    ['a non-ASCII digit', '\u0663'],
    ['a non-ASCII digit after letters', 'dev\u0661'],
    ['33 characters', 'a'.repeat(33)]
];

const NON_STRING_CONTEXT_VALUES: readonly (readonly [string, unknown])[] = [
    ['a number', 42],
    ['zero', 0],
    ['true', true],
    ['false', false],
    ['null', null],
    ['a list', ['dev']],
    ['an object', { suffix: 'dev' }]
];

const TOKEN_SUFFIXES: readonly (readonly [string, (stack: Stack) => string])[] = [
    ['a CfnParameter value', (stack) => new CfnParameter(stack, 'SuffixParameter').valueAsString],
    ['a lazy string', () => Lazy.string({ produce: () => 'dev' })],
    ['a pseudo-parameter', () => Aws.REGION]
];

const TOKEN_REJECTION = /nameSuffix|catalog\.databases\[0\]/;

describe('CrawlioExampleStack name suffix', () => {
    let workspace: UvWorkspaceFixture;
    let apps: ScratchApps;

    beforeAll(() => {
        workspace = UvWorkspaceFixture.create('exampleStackSuffix');
        apps = ScratchApps.create('exampleStackSuffix');
    });

    afterAll(() => {
        workspace.remove();
        apps.remove();
    });

    function newApp(context: Record<string, unknown> = {}): App {
        return apps.newApp({ ...BUNDLING_SKIPPED_CONTEXT, [PYTHON_WORKSPACE_CONTEXT_KEY]: workspace.root, ...context });
    }

    function synthesize(context: Record<string, unknown>, props?: CrawlioExampleStackProps): Template {
        return Template.fromStack(new CrawlioExampleStack(newApp(context), 'ExampleStack', props));
    }

    function messageOfRejected(context: Record<string, unknown>, props?: CrawlioExampleStackProps): string {
        return messageThrownBy(() => new CrawlioExampleStack(newApp(context), 'ExampleStack', props));
    }

    function glueDatabasesOf(template: Template): string[] {
        const glueResources = new CrawlioResources(template).permissionsOfFunction(INGEST_HANDLER).allowed.servicing('glue').resources;
        const names = glueResources.flatMap((resource) => GLUE_DATABASE_NAME.exec(resource)?.slice(1) ?? []);

        return sortedUnique(names);
    }

    describe('without a suffix', () => {
        it('keeps the example_lake database in every Glue ARN', () => {
            const template = synthesize({});

            expect(glueDatabasesOf(template)).toEqual([DATABASE]);
        });
    });

    describe.each(SUFFIX_CHANNELS)('given $description', ({ supply }) => {
        it('puts the suffix on the Glue database in every Glue ARN of the ingest role', () => {
            const { props, context } = supply('dev');

            const template = synthesize(context, props);

            expect(glueDatabasesOf(template)).toEqual(['example_lake_dev']);
        });

        it('mentions no Glue database or table without the suffix anywhere in the template', () => {
            const { props, context } = supply('dev');

            const template = synthesize(context, props);

            expect(JSON.stringify(template.toJSON())).not.toMatch(UNSUFFIXED_DATABASE_ARN);
        });

        it.each(VALID_SUFFIXES)('accepts the suffix "%s"', (suffix) => {
            const { props, context } = supply(suffix);

            const template = synthesize(context, props);

            expect(glueDatabasesOf(template)).toEqual([`example_lake_${suffix}`]);
        });
    });

    describe.each(SUFFIX_CHANNELS)('rejecting a suffix from $description', ({ supply, reference }) => {
        it.each(INVALID_SUFFIXES)('throws for %s naming where it came from', (_label, suffix) => {
            const { props, context } = supply(suffix);

            expect(messageOfRejected(context, props)).toMatch(reference);
        });
    });

    describe('rejecting a context value that is not a string', () => {
        it.each(NON_STRING_CONTEXT_VALUES)('throws for %s naming the context key', (_label, value) => {
            const message = messageOfRejected({ [NAME_SUFFIX_CONTEXT_KEY]: value });

            expect(message).toContain(NAME_SUFFIX_CONTEXT_KEY);
        });
    });

    describe('when both the prop and the context are given', () => {
        it('lets the prop win over the context', () => {
            const template = synthesize({ [NAME_SUFFIX_CONTEXT_KEY]: 'qa' }, { nameSuffix: 'dev' });

            expect(glueDatabasesOf(template)).toEqual(['example_lake_dev']);
            expect(JSON.stringify(template.toJSON())).not.toContain('example_lake_qa');
        });

        it('rejects an empty prop instead of falling back to the context', () => {
            const message = messageOfRejected({ [NAME_SUFFIX_CONTEXT_KEY]: 'qa' }, { nameSuffix: '' });

            expect(message).toMatch(/(?<!crawlio:)nameSuffix/);
        });
    });

    describe('given an unresolved token as the prop', () => {
        it.each(TOKEN_SUFFIXES)('rejects %s', (_label, create) => {
            const app = newApp();
            const nameSuffix = create(new Stack(app, 'Parameters'));

            const message = messageThrownBy(() => new CrawlioExampleStack(app, 'ExampleStack', { nameSuffix }));

            expect(message).toMatch(TOKEN_REJECTION);
        });
    });

    describe('given other stack props', () => {
        it('still passes them on to the stack', () => {
            const template = synthesize({}, { nameSuffix: 'dev', description: 'crawlio example with a suffix' });

            expect(template.toJSON().Description).toBe('crawlio example with a suffix');
        });
    });
});
