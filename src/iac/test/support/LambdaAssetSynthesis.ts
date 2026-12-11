import { App, AssetStaging, Stack } from 'aws-cdk-lib';
import { Template } from 'aws-cdk-lib/assertions';
import { Architecture, Code, Function as LambdaFunction, Runtime } from 'aws-cdk-lib/aws-lambda';
import { readdirSync, readFileSync } from 'fs';
import { join, resolve } from 'path';

interface LambdaCodeProperties {
    readonly S3Bucket?: unknown;
    readonly S3Key?: string;
    readonly ZipFile?: string;
}

interface AssetManifest {
    readonly files: { readonly [hash: string]: { readonly source: { readonly path: string } } };
}

const FUNCTION_HANDLER = 'crawlio.handlers.ingest.handler';
const ASSET_MANIFEST_SUFFIX = '.assets.json';
const ZIP_SUFFIX = /\.zip$/;

export const BUNDLING_SKIPPED_CONTEXT = { 'aws:cdk:bundling-stacks': []};

export function sourcePathOfFileAsset(outputDirectory: string, s3Key: string): string {
    const assetHash = s3Key.replace(ZIP_SUFFIX, '');
    for (const manifestName of readdirSync(outputDirectory).filter((name) => name.endsWith(ASSET_MANIFEST_SUFFIX))) {
        const manifest: AssetManifest = JSON.parse(readFileSync(join(outputDirectory, manifestName), 'utf8'));
        const asset = manifest.files[assetHash];
        if (asset !== undefined) {
            return resolve(outputDirectory, asset.source.path);
        }
    }

    throw new Error(`No file asset ${assetHash} in the asset manifests under ${outputDirectory}`);
}

export class LambdaCodeSynthesis {
    static run(outputDirectory: string, createCode: () => Code, context: { readonly [key: string]: unknown } = BUNDLING_SKIPPED_CONTEXT): LambdaCodeSynthesis {
        AssetStaging.clearAssetHashCache();
        const app = new App({ context, outdir: outputDirectory });
        const stack = new Stack(app, 'CodeStack');
        new LambdaFunction(stack, 'Function', {
            runtime: Runtime.PYTHON_3_14,
            architecture: Architecture.ARM_64,
            handler: FUNCTION_HANDLER,
            code: createCode()
        });
        const [lambdaFunction] = Object.values(Template.fromStack(stack).findResources('AWS::Lambda::Function'));

        return new LambdaCodeSynthesis(outputDirectory, lambdaFunction.Properties.Code);
    }

    private constructor(private readonly outputDirectory: string, readonly codeProperties: LambdaCodeProperties) {}

    get assetKey(): string {
        if (this.codeProperties.S3Key === undefined) {
            throw new Error(`The function code is not an S3 asset: ${JSON.stringify(this.codeProperties)}`);
        }

        return this.codeProperties.S3Key;
    }

    get assetHash(): string {
        return this.assetKey.replace(ZIP_SUFFIX, '');
    }

    get assetSourcePath(): string {
        return sourcePathOfFileAsset(this.outputDirectory, this.assetKey);
    }
}
