import { RemovalPolicy } from 'aws-cdk-lib';
import { CrawlioStateProps } from './CrawlioState';

export class TableRecovery {
    readonly pointInTimeRecovery: boolean;
    readonly deletionProtection: boolean;

    constructor({ removalPolicy, pointInTimeRecovery, deletionProtection }: CrawlioStateProps) {
        this.pointInTimeRecovery = pointInTimeRecovery ?? true;
        this.deletionProtection = deletionProtection ?? removalPolicy !== RemovalPolicy.DESTROY;
    }

    disabledProtections(): string[] {
        return [
            ...(this.pointInTimeRecovery ? [] : ['pointInTimeRecovery']),
            ...(this.deletionProtection ? [] : ['deletionProtection'])
        ];
    }
}
