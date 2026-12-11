import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

export interface CorpusEntry {
    readonly pattern: string;
    readonly accepted: boolean;
    readonly origin: string;
}

export const CORPUS_FILE = join(__dirname, '..', '..', '..', '..', 'shared-fixtures', 'partition-patterns', 'corpus.json');

const SUPPORTED_VERSION = 1;

export function readCorpusEntries(): CorpusEntry[] {
    if (!existsSync(CORPUS_FILE)) {
        throw new Error(`corpus not found: ${CORPUS_FILE}`);
    }
    const corpus: unknown = JSON.parse(readFileSync(CORPUS_FILE, 'utf8'));
    if (!isCorpus(corpus)) {
        throw new Error(`${CORPUS_FILE} must be { version: ${SUPPORTED_VERSION}, patterns: [{ pattern, accepted, origin }] }`);
    }

    return corpus.patterns;
}

export function readCorpusEntriesIfPresent(): CorpusEntry[] {
    return existsSync(CORPUS_FILE) ? readCorpusEntries() : [];
}

function isCorpus(value: unknown): value is { readonly version: number; readonly patterns: CorpusEntry[] } {
    return isRecord(value)
        && value.version === SUPPORTED_VERSION
        && Array.isArray(value.patterns)
        && value.patterns.every(isCorpusEntry);
}

function isCorpusEntry(value: unknown): value is CorpusEntry {
    return isRecord(value)
        && typeof value.pattern === 'string'
        && typeof value.accepted === 'boolean'
        && typeof value.origin === 'string';
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value);
}
