export type HiveTokenKind = 'word' | 'number' | 'symbol';

export interface HiveToken {
    readonly text: string;
    readonly kind: HiveTokenKind;
}
