import { Token } from 'aws-cdk-lib';

const PERMITTED_SUFFIX = /^[a-z0-9_]{1,32}$/;

export class NameSuffix {
    constructor(
        private readonly source: string,
        private readonly value: unknown
    ) {}

    literal(): string {
        if (typeof this.value !== 'string') {
            throw new Error(`${this.source} must be a string but was ${JSON.stringify(this.value)}`);
        }
        if (Token.isUnresolved(this.value)) {
            throw new Error(`${this.source} must be a literal known at synth time, but it is an unresolved token, so supply it through props or CDK context, never a CfnParameter`);
        }
        if (!PERMITTED_SUFFIX.test(this.value)) {
            throw new Error(`${this.source} must be 1 to 32 characters from a-z, 0-9 and _ but was "${this.value}"`);
        }

        return this.value;
    }
}
