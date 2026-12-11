import { DefaultTokenResolver, IPostProcessor, IResolvable, IResolveContext, Reference, StringConcat, Tokenization } from 'aws-cdk-lib';
import { IConstruct } from 'constructs';

class ReferenceTargetCollector extends DefaultTokenResolver {
    readonly targets: IConstruct[] = [];

    constructor() {
        super(new StringConcat());
    }

    resolveToken(token: IResolvable, context: IResolveContext, postProcessor: IPostProcessor): unknown {
        if (Reference.isReference(token)) {
            this.targets.push(token.target);
        }

        return super.resolveToken(token, context, postProcessor);
    }
}

export class ReferencedConstructs {
    constructor(private readonly scope: IConstruct) {}

    in(value: string): readonly IConstruct[] {
        const collector = new ReferenceTargetCollector();
        Tokenization.resolve(value, { scope: this.scope, resolver: collector });

        return collector.targets;
    }
}
