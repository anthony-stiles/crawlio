import { Token, Tokenization } from 'aws-cdk-lib';

export function containsEncodedListToken(text: string): boolean {
    return Token.isUnresolved([text]);
}

export function containsEncodedToken(text: string): boolean {
    return Tokenization.reverseString(text).tokens.length > 0 || containsEncodedListToken(text);
}

export function isEncodedTokenList(values: readonly string[]): boolean {
    return Token.isUnresolved(values);
}
