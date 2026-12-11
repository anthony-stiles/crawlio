import { SUPPLY_PER_STAGE_SUFFIXES, SynthTimeRejection } from './SynthTimeRejection';
import { containsDynamicReference } from './containsDynamicReference';
import { containsEncodedToken } from './containsEncodedToken';

const IAM_PATTERN_CHARACTER = /[*?$]/;
const CHARACTER_OUTSIDE_POLICY_CHARACTER_SET = /[^\t\n\r\u0020-\u00ff]/u;

export class PolicyLiteralValidator {
    constructor(
        private readonly property: string,
        private readonly value: string,
        private readonly remedy: string = SUPPLY_PER_STAGE_SUFFIXES
    ) {}

    validate(): void {
        this.requireKnownAtSynthTime();
        this.requireNoPatternCharacter();
        this.requirePolicyCharacterSet();
    }

    requireKnownAtSynthTime(): void {
        const rejection = new SynthTimeRejection(this.property, this.remedy);
        if (containsEncodedToken(this.value)) {
            throw rejection.because('it is an unresolved token');
        }
        if (containsDynamicReference(this.value)) {
            throw rejection.because('it contains a CloudFormation dynamic reference');
        }
    }

    private requireNoPatternCharacter(): void {
        const patternCharacter = IAM_PATTERN_CHARACTER.exec(this.value)?.[0];
        if (patternCharacter !== undefined) {
            throw new Error(`${this.property} must not contain "${patternCharacter}", IAM reads it as a pattern, but was "${this.value}"`);
        }
    }

    private requirePolicyCharacterSet(): void {
        if (CHARACTER_OUTSIDE_POLICY_CHARACTER_SET.test(this.value)) {
            throw new Error(`${this.property} must use only characters from U+0020 to U+00FF, tab, line feed and carriage return, but was "${this.value}"`);
        }
    }
}
