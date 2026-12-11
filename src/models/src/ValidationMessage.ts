const ROOT_POINTER = '/';
const LINE_BREAKS = /[\n\r\u0085\u2028\u2029]/g;
const HEX_RADIX = 16;
const UNICODE_ESCAPE_WIDTH = 4;

export function messageAt(pointer: string, detail: string): string {
    return `${escapeLineBreaks(pointer) || ROOT_POINTER}: ${detail}`;
}

export function quoted(text: string): string {
    return escapeLineBreaks(JSON.stringify(text));
}

function escapeLineBreaks(text: string): string {
    return text.replace(LINE_BREAKS, (lineBreak) => unicodeEscapeOf(lineBreak));
}

function unicodeEscapeOf(character: string): string {
    const hexDigits = character.charCodeAt(0).toString(HEX_RADIX).padStart(UNICODE_ESCAPE_WIDTH, '0');

    return `\\u${hexDigits}`;
}
