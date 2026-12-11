export class PortablePatternViolation extends Error {
    constructor(
        readonly reason: string,
        readonly position: number
    ) {
        super(`${reason} at position ${position}`);
        this.name = 'PortablePatternViolation';
    }
}
