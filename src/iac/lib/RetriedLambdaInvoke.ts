import { Duration } from 'aws-cdk-lib';
import { JitterType } from 'aws-cdk-lib/aws-stepfunctions';
import { LambdaInvoke, LambdaInvokeProps } from 'aws-cdk-lib/aws-stepfunctions-tasks';
import { Construct } from 'constructs';

const TRANSIENT_ERRORS = ['Lambda.TooManyRequestsException', 'TransientError'];
const RETRY_INTERVAL = Duration.seconds(2);
const RETRY_BACKOFF_RATE = 2;
const RETRY_MAXIMUM_ATTEMPTS = 6;
const RETRY_MAXIMUM_DELAY = Duration.seconds(30);

export class RetriedLambdaInvoke extends LambdaInvoke {
    constructor(scope: Construct, id: string, props: LambdaInvokeProps) {
        super(scope, id, props);

        this.addRetry({
            errors: TRANSIENT_ERRORS,
            interval: RETRY_INTERVAL,
            backoffRate: RETRY_BACKOFF_RATE,
            maxAttempts: RETRY_MAXIMUM_ATTEMPTS,
            maxDelay: RETRY_MAXIMUM_DELAY,
            jitterStrategy: JitterType.FULL
        });
    }
}
