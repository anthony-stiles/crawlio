import { SameStackResources } from './SameStackResources';
import { containsDynamicReference } from './containsDynamicReference';

const PSEUDO_PARAMETERS: ReadonlySet<string> = new Set(['AWS::Partition', 'AWS::Region', 'AWS::AccountId', 'AWS::URLSuffix']);
const COMPOSING_FUNCTIONS: ReadonlySet<string> = new Set(['Fn::Join', 'Fn::Select', 'Fn::Split']);
const DYNAMIC_REFERENCE_FINDING = 'a CloudFormation dynamic reference';
const UNRECOGNIZED_FINDING = 'a value that is neither a literal nor an allowed intrinsic function';

export class AllowedIntrinsics {
    constructor(private readonly sameStackResources: SameStackResources) {}

    findingIn(resolved: unknown): string | undefined {
        if (typeof resolved === 'string') {
            return containsDynamicReference(resolved) ? DYNAMIC_REFERENCE_FINDING : undefined;
        }
        if (Array.isArray(resolved)) {
            return this.firstFindingIn(resolved);
        }
        if (typeof resolved === 'object' && resolved !== null) {
            return this.findingInIntrinsic(Object.entries(resolved));
        }

        return undefined;
    }

    private firstFindingIn(elements: readonly unknown[]): string | undefined {
        return elements.map((element) => this.findingIn(element)).find((finding) => finding !== undefined);
    }

    private findingInIntrinsic(entries: readonly [string, unknown][]): string | undefined {
        if (entries.length !== 1) {
            return UNRECOGNIZED_FINDING;
        }
        const [[name, argument]] = entries;
        if (name === 'Ref') {
            return this.findingInReference(argument);
        }
        if (name === 'Fn::GetAtt') {
            return this.findingInAttribute(argument);
        }
        if (COMPOSING_FUNCTIONS.has(name)) {
            return this.findingIn(argument);
        }

        return `the intrinsic function ${name}`;
    }

    private findingInAttribute(argument: unknown): string | undefined {
        if (!Array.isArray(argument)) {
            return UNRECOGNIZED_FINDING;
        }
        const [logicalId, attribute]: unknown[] = argument;

        return this.findingInReference(logicalId) ?? this.findingIn(attribute);
    }

    private findingInReference(logicalId: unknown): string | undefined {
        if (typeof logicalId !== 'string') {
            return UNRECOGNIZED_FINDING;
        }
        if (PSEUDO_PARAMETERS.has(logicalId) || this.sameStackResources.includes(logicalId)) {
            return undefined;
        }

        return `a reference to "${logicalId}", which is neither an allowed pseudo-parameter nor a resource defined in this stack`;
    }
}
