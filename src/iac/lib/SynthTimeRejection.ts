export const SUPPLY_PER_STAGE_SUFFIXES = 'supply per-stage suffixes through props or CDK context, never a CfnParameter';

export class SynthTimeRejection {
    constructor(
        private readonly property: string,
        private readonly remedy: string = SUPPLY_PER_STAGE_SUFFIXES
    ) {}

    because(problem: string): Error {
        return new Error(`${this.property} must be a literal known at synth time, but ${problem}, so ${this.remedy}`);
    }
}
