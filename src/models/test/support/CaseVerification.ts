import { Acceptance, Rejection } from './ConfigCases';
import { expectAccepted, expectErrorAt } from './ValidationExpectations';

export function verifyRejections(rejections: readonly Rejection[]): void {
    it.each(rejections)('rejects $description', ({ document, pointer, messageFragments }) => {
        expectErrorAt(document, pointer, ...messageFragments);
    });
}

export function verifyAcceptances(acceptances: readonly Acceptance[]): void {
    it.each(acceptances)('accepts $description', ({ document }) => {
        expectAccepted(document);
    });
}
