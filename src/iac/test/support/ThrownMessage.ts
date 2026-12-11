export function messageThrownBy(action: () => unknown): string {
    try {
        action();
    } catch (error) {
        return error instanceof Error ? error.message : String(error);
    }

    throw new Error('Expected the action to throw');
}
