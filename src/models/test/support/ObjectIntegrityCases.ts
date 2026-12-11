import { JsonValue } from './ConfigDocument';

export interface RejectedIntegrity {
    readonly description: string;
    readonly integrity: JsonValue;
}

export const ALL_OBJECT_INTEGRITIES: string[] = ['etag', 'sha256'];

export const REJECTED_INTEGRITIES: RejectedIntegrity[] = [
    { description: 'a capitalised ETag', integrity: 'ETag' },
    { description: 'an upper case SHA256', integrity: 'SHA256' },
    { description: 'a mixed case Sha256', integrity: 'Sha256' },
    { description: 'md5', integrity: 'md5' },
    { description: 'crc32', integrity: 'crc32' },
    { description: 'an empty name', integrity: '' },
    { description: 'etag with a leading space', integrity: ' etag' },
    { description: 'sha256 with a trailing space', integrity: 'sha256 ' },
    { description: 'sha256 spelled with a hyphen', integrity: 'sha-256' },
    { description: 'a number', integrity: 1 },
    { description: 'zero', integrity: 0 },
    { description: 'true', integrity: true },
    { description: 'false', integrity: false },
    { description: 'a list holding a valid integrity', integrity: ['etag']},
    { description: 'an empty list', integrity: []},
    { description: 'an empty object', integrity: {}}
];
