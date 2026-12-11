import { IKey } from 'aws-cdk-lib/aws-kms';
import { CrawlioProps } from '../../lib';

export interface DataEncryptionProps {
    readonly dataEncryptionKeys?: readonly IKey[];
}

export interface ReconcileTuningProps {
    readonly reconcileItemConcurrency?: number;
    readonly reconcileTableConcurrency?: number;
    readonly reconcileToleratedFailurePercentage?: number;
}

export type CrawlioTestProps = CrawlioProps & DataEncryptionProps & ReconcileTuningProps;
