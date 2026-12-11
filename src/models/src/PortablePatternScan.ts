import { CharacterClassReader } from './CharacterClassReader';
import { EscapeReader } from './EscapeReader';
import { requireNotLoneSurrogate } from './PatternCharacters';
import { PatternCursor } from './PatternCursor';
import { MAX_CAPTURING_GROUPS, MAX_GROUP_DEPTH } from './PortablePatternLimits';
import { PortablePatternViolation } from './PortablePatternViolation';
import { QuantifierReader } from './QuantifierReader';

type Term = 'none' | 'atom' | 'assertion' | 'quantifier' | 'lazyQuantifier';
type GroupKind = 'capturing' | 'nonCapturing' | 'lookahead';
type Scanner = () => void;

const GROUP_MARKERS: ReadonlyMap<string, GroupKind> = new Map<string, GroupKind>([
    [':', 'nonCapturing'],
    ['=', 'lookahead'],
    ['!', 'lookahead']
]);

export class PortablePatternScan {
    private readonly cursor: PatternCursor;
    private readonly escapes: EscapeReader;
    private readonly classes: CharacterClassReader;
    private readonly quantifiers: QuantifierReader;
    private readonly openGroups: GroupKind[] = [];
    private previous: Term = 'none';
    private capturingGroupCount = 0;
    private readonly scanners: ReadonlyMap<string, Scanner> = new Map<string, Scanner>([
        ['\\', () => this.scanEscape()],
        ['[', () => this.scanClass()],
        ['(', () => this.openGroup()],
        [')', () => this.closeGroup()],
        ['|', () => this.scanAlternation()],
        ['^', () => this.scanAssertion()],
        ['$', () => this.scanAssertion()],
        ['.', () => this.scanAtom()],
        ['*', () => this.scanQuantifier()],
        ['+', () => this.scanQuantifier()],
        ['?', () => this.scanQuantifier()],
        ['{', () => this.scanQuantifier()],
        [']', () => this.rejectHere('unescaped ]')],
        ['}', () => this.rejectHere('unescaped }')]
    ]);

    constructor(pattern: string) {
        this.cursor = new PatternCursor(pattern);
        this.escapes = new EscapeReader(this.cursor);
        this.classes = new CharacterClassReader(this.cursor);
        this.quantifiers = new QuantifierReader(this.cursor);
    }

    run(): void {
        let character = this.cursor.peek();
        while (character !== undefined) {
            this.scan(character);
            character = this.cursor.peek();
        }
        if (this.openGroups.length > 0) {
            this.rejectHere('missing )');
        }
    }

    private scan(character: string): void {
        const scanner = this.scanners.get(character);
        if (scanner === undefined) {
            this.scanLiteral(character);
        } else {
            scanner();
        }
    }

    private scanLiteral(character: string): void {
        requireNotLoneSurrogate(character, this.cursor.position);
        this.scanAtom();
    }

    private scanAtom(): void {
        this.cursor.skip();
        this.previous = 'atom';
    }

    private scanAssertion(): void {
        this.cursor.skip();
        this.previous = 'assertion';
    }

    private scanAlternation(): void {
        this.cursor.skip();
        this.previous = 'none';
    }

    private scanEscape(): void {
        const meaning = this.escapes.readOutsideClass();
        this.previous = meaning.kind === 'boundary' ? 'assertion' : 'atom';
    }

    private scanClass(): void {
        this.classes.skipClass();
        this.previous = 'atom';
    }

    private openGroup(): void {
        const start = this.cursor.position;
        const kind = this.readGroupKind(start);
        this.requireDepthBelowLimit(start);
        this.countCapturingGroup(kind, start);
        this.openGroups.push(kind);
        this.previous = 'none';
    }

    private requireDepthBelowLimit(start: number): void {
        if (this.openGroups.length >= MAX_GROUP_DEPTH) {
            throw new PortablePatternViolation(`group nesting deeper than ${MAX_GROUP_DEPTH}`, start);
        }
    }

    private countCapturingGroup(kind: GroupKind, start: number): void {
        if (kind !== 'capturing') {
            return;
        }
        if (this.capturingGroupCount >= MAX_CAPTURING_GROUPS) {
            throw new PortablePatternViolation(`more than ${MAX_CAPTURING_GROUPS} capturing groups`, start);
        }
        this.capturingGroupCount += 1;
    }

    private readGroupKind(start: number): GroupKind {
        this.cursor.skip();
        if (!this.cursor.skipIf('?')) {
            return 'capturing';
        }
        const marker = this.cursor.peek() ?? '';
        const kind = GROUP_MARKERS.get(marker);
        if (kind === undefined) {
            throw new PortablePatternViolation(`unsupported group (?${marker}`, start);
        }
        this.cursor.skip();

        return kind;
    }

    private closeGroup(): void {
        const kind = this.openGroups.pop();
        if (kind === undefined) {
            this.rejectHere('unbalanced )');
        }
        this.cursor.skip();
        this.previous = kind === 'lookahead' ? 'assertion' : 'atom';
    }

    private scanQuantifier(): void {
        const start = this.cursor.position;
        const symbol = this.cursor.peek() ?? '';
        this.quantifiers.skipQuantifier();
        this.requireRepeatable(symbol, start);
        this.previous = this.cursor.skipIf('?') ? 'lazyQuantifier' : 'quantifier';
    }

    private requireRepeatable(symbol: string, start: number): void {
        if (this.previous !== 'atom') {
            throw new PortablePatternViolation(this.unrepeatableReason(symbol), start);
        }
    }

    private unrepeatableReason(symbol: string): string {
        if (this.previous === 'none') {
            return `quantifier ${symbol} with nothing to repeat`;
        }
        if (this.previous === 'assertion') {
            return `quantified assertion with ${symbol}`;
        }

        return this.previous === 'quantifier' && symbol === '+' ? 'possessive quantifier' : 'repeated quantifier';
    }

    private rejectHere(reason: string): never {
        throw new PortablePatternViolation(reason, this.cursor.position);
    }
}
