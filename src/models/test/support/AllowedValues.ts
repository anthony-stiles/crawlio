import { errorsOf } from './ValidationExpectations';

const ALLOWED_VALUES_LISTING = /must be equal to one of the allowed values: (.+)$/;

export function allowedValuesAt(input: unknown, pointer: string): string[] {
    const listings = errorsOf(input)
        .filter((error) => error.startsWith(`${pointer}: `))
        .flatMap((error) => ALLOWED_VALUES_LISTING.exec(error)?.[1] ?? []);

    return listings.flatMap((listing) => listing.split(', ')).sort();
}

export function sorted(values: readonly string[]): string[] {
    return [...values].sort();
}
