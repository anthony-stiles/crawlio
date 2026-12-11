import { Token } from 'aws-cdk-lib';
import { CfnBucket, IBucket } from 'aws-cdk-lib/aws-s3';

export class ArchiveEncryptionValidator {
    constructor(
        private readonly path: string,
        private readonly archiveBucket: IBucket
    ) {}

    validate(): void {
        if (this.archiveBucket.encryptionKey !== undefined) {
            throw new Error(
                `${this.path} "${this.bucketName}" is encrypted with a customer KMS key, but the archive must use SSE-S3 (S3-managed encryption) ` +
                    'because crawlio is never granted kms:GenerateDataKey'
            );
        }
    }

    private get bucketName(): string {
        return this.literalBucketName ?? this.archiveBucket.node.path;
    }

    private get literalBucketName(): string | undefined {
        const { defaultChild } = this.archiveBucket.node;
        const declaredName = defaultChild instanceof CfnBucket ? defaultChild.bucketName : undefined;

        return [this.archiveBucket.bucketName, declaredName].find((name): name is string => name !== undefined && !Token.isUnresolved(name));
    }
}
