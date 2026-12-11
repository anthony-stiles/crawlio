import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import { ResultWriter, ResultWriterV2 } from 'aws-cdk-lib/aws-stepfunctions';
import { ArchiveLocation } from './ArchiveLocation';

const RESULT_WRITING_ACTIONS = ['s3:PutObject', 's3:ListMultipartUploadParts', 's3:AbortMultipartUpload'];

function allowWritingResults(archive: ArchiveLocation): PolicyStatement {
    return new PolicyStatement({
        actions: RESULT_WRITING_ACTIONS,
        resources: [archive.reconcileResultsObjectsArn]
    });
}

export class ReconcileResultWriter extends ResultWriter {
    constructor(private readonly archive: ArchiveLocation) {
        super({ bucket: archive.bucket, prefix: archive.reconcileResultsPrefix });
    }

    override providePolicyStatements(): PolicyStatement[] {
        return [allowWritingResults(this.archive)];
    }
}

export class ReconcileResultWriterV2 extends ResultWriterV2 {
    constructor(private readonly archive: ArchiveLocation) {
        super({ bucket: archive.bucket, prefix: archive.reconcileResultsPrefix });
    }

    override providePolicyStatements(): PolicyStatement[] {
        return [allowWritingResults(this.archive)];
    }
}
