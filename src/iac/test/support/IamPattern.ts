const POLICY_TOKEN = /\$\{[*?$]\}|\$\{[^}]*\}|[*?]|[^$*?]+|\$/g;
const REGEXP_SPECIAL_CHARACTERS = /[.*+?^${}()|[\]\\]/g;

const EXPRESSIONS_BY_TOKEN: Readonly<Record<string, string>> = {
    '${*}': '\\*',
    '${?}': '\\?',
    '${$}': '\\$',
    '*': '[\\s\\S]*',
    '?': '[\\s\\S]'
};

function expressionFor(token: string): string {
    if (token in EXPRESSIONS_BY_TOKEN) {
        return EXPRESSIONS_BY_TOKEN[token];
    }

    return token.startsWith('${') ? '[\\s\\S]*' : token.replace(REGEXP_SPECIAL_CHARACTERS, '\\$&');
}

export class IamPattern {
    private readonly expression: RegExp;

    constructor(pattern: string) {
        const tokens = pattern.match(POLICY_TOKEN) ?? [];

        this.expression = new RegExp(`^${tokens.map(expressionFor).join('')}$`);
    }

    matches(candidate: string): boolean {
        return this.expression.test(candidate);
    }
}

export function patternsMatching(patterns: readonly string[], candidate: string): string[] {
    return patterns.filter((pattern) => new IamPattern(pattern).matches(candidate));
}
