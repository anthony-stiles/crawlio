import { SynthTimeRejection } from './SynthTimeRejection';
import { isEncodedTokenList } from './containsEncodedToken';

export class PolicyLiteralListValidator {
    constructor(
        private readonly property: string,
        private readonly values: readonly string[]
    ) {}

    requireKnownAtSynthTime(): void {
        if (isEncodedTokenList(this.values)) {
            throw new SynthTimeRejection(this.property).because('it is an unresolved token list');
        }
    }
}
