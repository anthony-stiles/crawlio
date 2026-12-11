const PSEUDO_PARAMETER_TEXT: ReadonlyMap<string, string> = new Map([
    ['AWS::Partition', 'aws-us-gov'],
    ['AWS::Region', 'ap-southeast-4'],
    ['AWS::AccountId', '123456789012'],
    ['AWS::URLSuffix', 'amazonaws.com']
]);
const REFERENCE_TEXT = 'r'.repeat(64);
const ATTRIBUTE_TEXT = 'a'.repeat(128);

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export class WorstCaseSubstitution {
    of(resolved: unknown): unknown {
        if (Array.isArray(resolved)) {
            return resolved.map((element) => this.of(element));
        }
        if (!isRecord(resolved)) {
            return resolved;
        }
        const entries = Object.entries(resolved);
        if (entries.length === 1 && this.isIntrinsic(entries[0][0])) {
            return this.substituted(entries[0][0], entries[0][1]);
        }

        return Object.fromEntries(entries.map(([key, child]) => [key, this.of(child)]));
    }

    private isIntrinsic(key: string): boolean {
        return key === 'Ref' || key.startsWith('Fn::');
    }

    private substituted(intrinsic: string, argument: unknown): unknown {
        switch (intrinsic) {
        case 'Ref':
            return this.referenced(argument);
        case 'Fn::Join':
            return this.joined(argument);
        case 'Fn::Split':
            return this.split(argument);
        case 'Fn::Select':
            return this.selected(argument);
        default:
            return ATTRIBUTE_TEXT;
        }
    }

    private referenced(target: unknown): string {
        return PSEUDO_PARAMETER_TEXT.get(String(target)) ?? REFERENCE_TEXT;
    }

    private joined(argument: unknown): unknown {
        if (!Array.isArray(argument) || typeof argument[0] !== 'string' || !Array.isArray(argument[1])) {
            return ATTRIBUTE_TEXT;
        }

        return argument[1].map((part) => String(this.of(part))).join(argument[0]);
    }

    private split(argument: unknown): unknown {
        if (!Array.isArray(argument) || typeof argument[0] !== 'string') {
            return ATTRIBUTE_TEXT;
        }

        return String(this.of(argument[1])).split(argument[0]);
    }

    private selected(argument: unknown): unknown {
        if (!Array.isArray(argument)) {
            return ATTRIBUTE_TEXT;
        }
        const options = this.of(argument[1]);

        return (Array.isArray(options) ? options.at(Number(argument[0])) : undefined) ?? REFERENCE_TEXT;
    }
}
