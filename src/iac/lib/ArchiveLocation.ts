import { IBucket } from 'aws-cdk-lib/aws-s3';

const RECONCILE_PLAN_FOLDER = 'reconcile/';
const RECONCILE_RESULTS_FOLDER = `${RECONCILE_PLAN_FOLDER}results/`;

export class ArchiveLocation {
    constructor(
        readonly bucket: IBucket,
        private readonly prefix: string
    ) {}

    get uri(): string {
        return `s3://${this.bucket.bucketName}/${this.prefix}`;
    }

    get objectsArn(): string {
        return this.bucket.arnForObjects(`${this.prefix}*`);
    }

    get reconcilePlanObjectsArn(): string {
        return this.bucket.arnForObjects(`${this.prefix}${RECONCILE_PLAN_FOLDER}*`);
    }

    get reconcileResultsPrefix(): string {
        return `${this.prefix}${RECONCILE_RESULTS_FOLDER}`;
    }

    get reconcileResultsObjectsArn(): string {
        return this.bucket.arnForObjects(`${this.reconcileResultsPrefix}*`);
    }
}
