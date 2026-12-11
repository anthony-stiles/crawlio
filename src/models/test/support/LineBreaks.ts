const PYTHON_LINE_BREAKS: readonly string[] = ['\n', '\r', '\u000b', '\u000c', '\u001c', '\u001d', '\u001e', '\u0085', '\u2028', '\u2029'];

export function lineBreaksIn(text: string): string[] {
    return PYTHON_LINE_BREAKS.filter((lineBreak) => text.includes(lineBreak));
}
