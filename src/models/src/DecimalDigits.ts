import { HiveTypeError } from './HiveTypeError';

const MAXIMUM_DIGIT_COUNT = 4300;

export class DecimalDigits {
    valueOf(digits: string): number {
        if (digits.length > MAXIMUM_DIGIT_COUNT) {
            throw new HiveTypeError(`number is too long: ${digits.length} digits`);
        }

        return Number(digits);
    }
}
