import { App } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { rmSync } from 'fs';
import { join } from 'path';
import { CrawlioExampleStack, PYTHON_WORKSPACE_CONTEXT_KEY } from '../../lib/CrawlioExampleStack';
import { CrawlioResources } from './CrawlioResources';
import { BUNDLING_SKIPPED_CONTEXT } from './LambdaAssetSynthesis';
import { UvWorkspaceFixture } from './UvWorkspaceFixture';

const OUTPUT_ROOT = join(__dirname, '..', '..', 'cdk.out', 'test');

export class ExampleStackResources {
    static synthesize(name: string): ExampleStackResources {
        const workspace = UvWorkspaceFixture.create(name);
        const outputDirectory = join(OUTPUT_ROOT, name);
        const context = { ...BUNDLING_SKIPPED_CONTEXT, [PYTHON_WORKSPACE_CONTEXT_KEY]: workspace.root };
        const app = new App({ context, outdir: outputDirectory });
        const template = Template.fromStack(new CrawlioExampleStack(app, 'ExampleStack'));

        return new ExampleStackResources(new CrawlioResources(template), workspace, outputDirectory);
    }

    private constructor(
        readonly resources: CrawlioResources,
        private readonly workspace: UvWorkspaceFixture,
        private readonly outputDirectory: string
    ) {}

    remove(): void {
        this.workspace.remove();
        rmSync(this.outputDirectory, { recursive: true, force: true });
    }
}
