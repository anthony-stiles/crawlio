import { Stack } from 'aws-cdk-lib';
import { IEventBus } from 'aws-cdk-lib/aws-events';
import { IKey } from 'aws-cdk-lib/aws-kms';
import { IBucket } from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import { AllowedIntrinsics } from './AllowedIntrinsics';
import { ReferencedConstructs } from './ReferencedConstructs';
import { SameStackResources } from './SameStackResources';
import { containsEncodedListToken } from './containsEncodedToken';

const OTHER_STACK_FINDING = 'a resource defined in another stack';
const LIST_TOKEN_FINDING = 'an encoded list token inside a string';
const REMEDY =
    'so pass a literal, a pseudo-parameter or a resource defined in the same stack, and supply per-stage values through props or CDK context, never a CfnParameter';

export class SynthTimeResources {
    private readonly stack: Stack;
    private readonly allowedIntrinsics: AllowedIntrinsics;
    private readonly referencedConstructs: ReferencedConstructs;

    constructor(scope: Construct) {
        this.stack = Stack.of(scope);
        this.allowedIntrinsics = new AllowedIntrinsics(new SameStackResources(this.stack));
        this.referencedConstructs = new ReferencedConstructs(scope);
    }

    requireBucket(path: string, bucket: IBucket): void {
        this.requireKnownAtSynthTime(path, [bucket.bucketName, bucket.bucketArn]);
    }

    requireKey(path: string, key: IKey): void {
        this.requireKnownAtSynthTime(path, [key.keyArn]);
    }

    requireEventBus(path: string, eventBus: IEventBus): void {
        this.requireKnownAtSynthTime(path, [eventBus.eventBusArn]);
    }

    private requireKnownAtSynthTime(path: string, identifiers: readonly string[]): void {
        const finding = identifiers.map((identifier) => this.findingIn(identifier)).find((candidate) => candidate !== undefined);
        if (finding !== undefined) {
            throw new Error(`${path} must be known at synth time, but it uses ${finding}, ${REMEDY}`);
        }
    }

    private findingIn(identifier: string): string | undefined {
        if (containsEncodedListToken(identifier)) {
            return LIST_TOKEN_FINDING;
        }

        return this.allowedIntrinsics.findingIn(this.stack.resolve(identifier)) ?? this.originFindingIn(identifier);
    }

    private originFindingIn(identifier: string): string | undefined {
        const isFromAnotherStack = this.referencedConstructs.in(identifier).some((target) => Stack.of(target) !== this.stack);

        return isFromAnotherStack ? OTHER_STACK_FINDING : undefined;
    }
}
