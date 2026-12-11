import { JsonObject } from './ConfigDocument';

export interface Rejection {
    readonly description: string;
    readonly document: JsonObject;
    readonly pointer: string;
    readonly messageFragments: readonly string[];
}

export interface Acceptance {
    readonly description: string;
    readonly document: JsonObject;
}

export function rejection(description: string, document: JsonObject, pointer: string, ...messageFragments: string[]): Rejection {
    return { description, document, pointer, messageFragments };
}

export function acceptance(description: string, document: JsonObject): Acceptance {
    return { description, document };
}
