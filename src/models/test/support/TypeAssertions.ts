export type IsExactly<Actual, Expected> = (<Candidate>() => Candidate extends Actual ? 1 : 2) extends (<Candidate>() => Candidate extends Expected ? 1 : 2) ? true : false;

export function expectExactType<Actual, Expected>(_isExact: IsExactly<Actual, Expected>): void {
    return undefined;
}
