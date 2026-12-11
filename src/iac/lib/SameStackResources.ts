import { CfnResource, Stack } from 'aws-cdk-lib';

export class SameStackResources {
    private knownLogicalIds?: ReadonlySet<string>;

    constructor(private readonly stack: Stack) {}

    includes(logicalId: string): boolean {
        this.knownLogicalIds ??= this.collectLogicalIds();

        return this.knownLogicalIds.has(logicalId);
    }

    private collectLogicalIds(): ReadonlySet<string> {
        const resources = this.stack.node
            .findAll()
            .filter((construct): construct is CfnResource => CfnResource.isCfnResource(construct) && Stack.of(construct) === this.stack);

        return new Set(resources.map(({ logicalId }) => this.stack.resolve(logicalId)));
    }
}
