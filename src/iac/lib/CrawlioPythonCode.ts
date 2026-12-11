import { AssetHashType, BundlingOptions, DockerImage } from 'aws-cdk-lib';
import { Code } from 'aws-cdk-lib/aws-lambda';
import { BundleFingerprint } from './BundleFingerprint';
import { BundlingRecipe } from './BundlingRecipe';
import { BundlingToolchain, CRAWLIO_BUNDLING_TOOLCHAIN } from './BundlingToolchain';
import { BundlingToolchainValidator } from './BundlingToolchainValidator';
import { DockerBundlingScript } from './DockerBundlingScript';
import { CommandRunner, UvCrossInstall } from './UvCrossInstall';
import { UvWorkspace } from './UvWorkspace';

export interface CrawlioPythonCodeOptions {
    readonly bundlingToolchain?: BundlingToolchain;
    readonly runner?: CommandRunner;
}

export class CrawlioPythonCode {
    static fromUvWorkspace(workspaceRoot: string, options: CrawlioPythonCodeOptions = {}): Code {
        const toolchain = CrawlioPythonCode.validatedToolchainOf(options);
        const workspace = new UvWorkspace(workspaceRoot);
        workspace.requireCrawlioProject();

        return Code.fromAsset(workspaceRoot, {
            assetHashType: AssetHashType.CUSTOM,
            assetHash: new BundleFingerprint(workspace, toolchain, new BundlingRecipe(toolchain).text).digest(),
            bundling: CrawlioPythonCode.bundlingFor(workspaceRoot, toolchain, options.runner)
        });
    }

    static bundlingOptions(workspaceRoot: string, options: CrawlioPythonCodeOptions = {}): BundlingOptions {
        return CrawlioPythonCode.bundlingFor(workspaceRoot, CrawlioPythonCode.validatedToolchainOf(options), options.runner);
    }

    private static validatedToolchainOf({ bundlingToolchain = CRAWLIO_BUNDLING_TOOLCHAIN }: CrawlioPythonCodeOptions): BundlingToolchain {
        const validated = new BundlingToolchainValidator(bundlingToolchain).validated();

        return Object.freeze({ ...validated, uvWheelSha256: Object.freeze([...validated.uvWheelSha256]) });
    }

    private static bundlingFor(workspaceRoot: string, toolchain: BundlingToolchain, runner: CommandRunner | undefined): BundlingOptions {
        return {
            image: DockerImage.fromRegistry(toolchain.builderImage),
            platform: toolchain.architecture.dockerPlatform,
            local: new UvCrossInstall(workspaceRoot, runner, toolchain),
            command: ['bash', '-c', new DockerBundlingScript(toolchain).render()]
        };
    }
}
