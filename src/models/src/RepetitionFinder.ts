export interface Repetition {
    readonly index: number;
    readonly firstIndex: number;
}

export class RepetitionFinder {
    find(keys: readonly string[]): readonly Repetition[] {
        const firstIndexByKey = new Map<string, number>();
        const repetitions: Repetition[] = [];
        keys.forEach((key, index) => {
            const firstIndex = firstIndexByKey.get(key);
            if (firstIndex === undefined) {
                firstIndexByKey.set(key, index);
            } else {
                repetitions.push({ index, firstIndex });
            }
        });

        return repetitions;
    }
}
