import { CfnFunction, Function as LambdaFunction } from 'aws-cdk-lib/aws-lambda';
import { Crawlio } from '../../lib';

function isHandledBy(handler: string): (construct: unknown) => construct is LambdaFunction {
    return (construct): construct is LambdaFunction =>
        construct instanceof LambdaFunction && (construct.node.defaultChild as CfnFunction).handler === handler;
}

export function lambdaFunctionOf(crawlio: Crawlio, handler: string): LambdaFunction {
    const [lambda] = crawlio.node.findAll().filter(isHandledBy(handler));

    return lambda;
}
