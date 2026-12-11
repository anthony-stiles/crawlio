import { PortablePatternGrammar, PortablePatternViolation } from '../../src/PortablePatternGrammar';

const grammar = new PortablePatternGrammar();

export function violationOf(pattern: string): PortablePatternViolation {
    try {
        grammar.check(pattern);
    } catch (error) {
        if (error instanceof PortablePatternViolation) {
            return error;
        }
        throw error;
    }

    throw new Error(`Expected the pattern ${JSON.stringify(pattern.slice(0, 80))} to be rejected but it was accepted`);
}
