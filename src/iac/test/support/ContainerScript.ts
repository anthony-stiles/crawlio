import { BundlingOptions } from 'aws-cdk-lib';

const LINE_CONTINUATION = /\\\n\s*/g;
const WHITESPACE = /\s+/;
const QUOTES = /['"]/g;

export function bundlingScriptOf(options: BundlingOptions): string {
    const [, , script] = options.command ?? [];
    if (script === undefined) {
        throw new Error(`Expected a bash -c script but found ${JSON.stringify(options.command)}`);
    }

    return script;
}

export class ContainerScript {
    readonly text: string;

    constructor(script: string) {
        this.text = script.replace(LINE_CONTINUATION, ' ');
    }

    get firstLine(): string {
        return this.text.split('\n')[0];
    }

    get lines(): string[] {
        return this.text.split('\n').map((line) => line.trimStart().trimEnd()).filter((line) => line !== '');
    }

    positionOf(pattern: RegExp): number {
        return this.text.search(pattern);
    }

    linesContaining(fragment: string): string[] {
        return this.lines.filter((line) => line.includes(fragment));
    }

    tokensOfCommand(...leadingWords: string[]): string[] {
        for (const line of this.lines) {
            const tokens = line.split(WHITESPACE).map((token) => token.replace(QUOTES, ''));
            const start = tokens.findIndex((_token, index) => leadingWords.every((word, offset) => tokens[index + offset] === word));
            if (start !== -1) {
                return tokens.slice(start);
            }
        }

        return [];
    }
}

export function containsInOrder(tokens: readonly string[], expected: readonly string[]): boolean {
    let searchFrom = 0;
    for (const token of expected) {
        const found = tokens.indexOf(token, searchFrom);
        if (found === -1) {
            return false;
        }
        searchFrom = found + 1;
    }

    return true;
}
