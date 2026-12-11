import { CfnFunction } from 'aws-cdk-lib/aws-lambda';
import { Crawlio } from '../../lib';
import { CrawlioFixture } from './CrawlioFixture';
import { CrawlioFunctionSpec } from './CrawlioFunctions';
import { RolePermissions } from './RolePermissions';

function isFunctionHandledBy(handler: string): (construct: unknown) => construct is CfnFunction {
    return (construct): construct is CfnFunction => construct instanceof CfnFunction && construct.handler === handler;
}

export function permissionsOfCrawlio(fixture: CrawlioFixture, crawlio: Crawlio, { handler }: CrawlioFunctionSpec): RolePermissions {
    const [lambda] = crawlio.node.findAll().filter(isFunctionHandledBy(handler));
    const role = fixture.resources.roleOf(fixture.resourceFor(lambda.ref));

    return fixture.resources.permissionsOf(role);
}
