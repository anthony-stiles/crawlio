import { allowedValuesAt, sorted } from './support/AllowedValues';
import { verifyAcceptances, verifyRejections } from './support/CaseVerification';
import { Acceptance, Rejection, acceptance, rejection } from './support/ConfigCases';
import { JsonObject, documentWith } from './support/ConfigDocument';
import { ALL_EVENT_ORIGINS } from './support/ConfigVocabulary';

interface SinkUnderTest {
    readonly name: string;
    readonly path: string;
}

interface AcceptedFilter {
    readonly description: string;
    readonly filter: JsonObject;
}

interface RejectedFilter extends AcceptedFilter {
    readonly errorPointer: string;
}

const SINKS_UNDER_TEST: SinkUnderTest[] = [
    { name: 'a log sink', path: '/sinks/0' },
    { name: 'an eventbridge sink', path: '/sinks/1' }
];

const ACCEPTED_FILTERS: AcceptedFilter[] = [
    { description: 'operator alone', filter: { origins: ['operator']}},
    { description: 'operator after notification', filter: { origins: ['notification', 'operator']}},
    { description: 'operator before reconcile', filter: { origins: ['operator', 'reconcile']}},
    { description: 'every origin', filter: { origins: ALL_EVENT_ORIGINS }}
];

const REJECTED_FILTERS: RejectedFilter[] = [
    { description: 'operator listed twice', filter: { origins: ['operator', 'operator']}, errorPointer: '/origins' },
    { description: 'operator listed twice around another origin', filter: { origins: ['operator', 'reconcile', 'operator']}, errorPointer: '/origins' },
    { description: 'a capitalised operator', filter: { origins: ['Operator']}, errorPointer: '/origins/0' },
    { description: 'an upper case operator', filter: { origins: ['OPERATOR']}, errorPointer: '/origins/0' },
    { description: 'operator with a leading space', filter: { origins: [' operator']}, errorPointer: '/origins/0' },
    { description: 'operator with a trailing line feed', filter: { origins: ['operator\n']}, errorPointer: '/origins/0' },
    { description: 'operator with a trailing non-breaking space', filter: { origins: ['operator\u00a0']}, errorPointer: '/origins/0' },
    { description: 'operator spelled with a Cyrillic o', filter: { origins: ['\u043eperator']}, errorPointer: '/origins/0' },
    { description: 'an empty origin', filter: { origins: ['']}, errorPointer: '/origins/0' },
    { description: 'null as the only origin', filter: { origins: [null]}, errorPointer: '/origins/0' },
    { description: 'a number as the only origin', filter: { origins: [1]}, errorPointer: '/origins/0' },
    { description: 'true as the only origin', filter: { origins: [true]}, errorPointer: '/origins/0' },
    { description: 'a list inside the origins', filter: { origins: [['operator']]}, errorPointer: '/origins/0' },
    { description: 'an object as the only origin', filter: { origins: [{ origin: 'operator' }]}, errorPointer: '/origins/0' },
    { description: 'operator followed by an unknown origin', filter: { origins: ['operator', 'webhook']}, errorPointer: '/origins/1' },
    { description: 'operator followed by a capitalised copy of itself', filter: { origins: ['operator', 'Operator']}, errorPointer: '/origins/1' },
    { description: 'null in place of the origins list', filter: { origins: null }, errorPointer: '/origins' },
    { description: 'operator written as a string instead of a list', filter: { origins: 'operator' }, errorPointer: '/origins' },
    { description: 'an object in place of the origins list', filter: { origins: { operator: true }}, errorPointer: '/origins' },
    { description: 'an empty origins list', filter: { origins: []}, errorPointer: '/origins' },
    { description: 'a plural operator', filter: { origins: ['operators']}, errorPointer: '/origins/0' },
    { description: 'operator as an event type', filter: { events: ['operator']}, errorPointer: '/events/0' },
    { description: 'operator as a table mode', filter: { modes: ['operator']}, errorPointer: '/modes/0' }
];

const ACCEPTANCES: Acceptance[] = SINKS_UNDER_TEST.flatMap(({ name, path }) => ACCEPTED_FILTERS.map(({ description, filter }) => (
    acceptance(`${description} in the filter of ${name}`, documentWith(`${path}/filter`, filter))
)));

const REJECTIONS: Rejection[] = SINKS_UNDER_TEST.flatMap(({ name, path }) => REJECTED_FILTERS.map(({ description, filter, errorPointer }) => (
    rejection(`${description} in the filter of ${name}`, documentWith(`${path}/filter`, filter), `${path}/filter${errorPointer}`)
)));

verifyAcceptances(ACCEPTANCES);

verifyRejections(REJECTIONS);

describe.each(SINKS_UNDER_TEST)('origins in the filter of $name', ({ path }) => {
    it('names exactly notification, reconcile and operator as allowed when rejecting an unknown origin', () => {
        const document = documentWith(`${path}/filter`, { origins: ['webhook']});

        const allowedOrigins = allowedValuesAt(document, `${path}/filter/origins/0`);

        expect(allowedOrigins).toEqual(sorted(ALL_EVENT_ORIGINS));
    });
});
