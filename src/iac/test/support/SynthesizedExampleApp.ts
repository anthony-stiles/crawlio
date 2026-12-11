import { App } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { rmSync } from 'fs';
import { join } from 'path';
import { CrawlioExampleStack, PYTHON_WORKSPACE_CONTEXT_KEY } from '../../lib/CrawlioExampleStack';
import { CrawlioResources } from './CrawlioResources';
import { BUNDLING_SKIPPED_CONTEXT } from './LambdaAssetSynthesis';
import { UvWorkspaceFixture } from './UvWorkspaceFixture';

const OUTPUT_DIRECTORY = join(__dirname, '..', '..', 'cdk.out', 'test', 'InterfacesContract');

export class SynthesizedExampleApp {
    static synthesize(): SynthesizedExampleApp {
        const workspace = UvWorkspaceFixture.create('interfacesContract');
        const context = { ...BUNDLING_SKIPPED_CONTEXT, [PYTHON_WORKSPACE_CONTEXT_KEY]: workspace.root };
        const app = new App({ context, outdir: OUTPUT_DIRECTORY });
        const template = Template.fromStack(new CrawlioExampleStack(app, 'ExampleStack'));

        return new SynthesizedExampleApp(new CrawlioResources(template), workspace);
    }

    private constructor(readonly resources: CrawlioResources, private readonly workspace: UvWorkspaceFixture) {}

    remove(): void {
        this.workspace.remove();
        rmSync(OUTPUT_DIRECTORY, { recursive: true, force: true });
    }
}
