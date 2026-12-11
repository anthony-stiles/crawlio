import { IBucket } from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import { CrawlioState } from '../../lib';

export class StateWithReplacedArchiveBucket extends CrawlioState {
    constructor(scope: Construct, id: string, replacementArchiveBucket: IBucket) {
        super(scope, id);
        Object.defineProperty(this, 'archiveBucket', { value: replacementArchiveBucket });
    }
}
