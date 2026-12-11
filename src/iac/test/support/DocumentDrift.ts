export class DocumentDrift {
    static between(subject: string, documented: readonly string[], synthesized: readonly string[]): DocumentDrift {
        const documentedSet = new Set(documented);
        const synthesizedSet = new Set(synthesized);

        return new DocumentDrift(
            subject,
            [...synthesizedSet].filter((item) => !documentedSet.has(item)).sort(),
            [...documentedSet].filter((item) => !synthesizedSet.has(item)).sort()
        );
    }

    static describeAll(drifts: readonly DocumentDrift[]): string[] {
        return drifts.filter((drift) => drift.hasDrifted).map((drift) => drift.description);
    }

    private constructor(
        private readonly subject: string,
        private readonly missingFromDocument: readonly string[],
        private readonly missingFromTemplate: readonly string[]
    ) {}

    get hasDrifted(): boolean {
        return this.missingFromDocument.length > 0 || this.missingFromTemplate.length > 0;
    }

    get description(): string {
        const parts = [
            this.missingFromDocument.length > 0 ? `in the template but missing from interfaces.md: ${this.missingFromDocument.join(', ')}` : '',
            this.missingFromTemplate.length > 0 ? `in interfaces.md but absent from the template: ${this.missingFromTemplate.join(', ')}` : ''
        ];

        return `${this.subject}: ${parts.filter((part) => part !== '').join('; ')}`;
    }
}
