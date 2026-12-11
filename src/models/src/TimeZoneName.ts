import { IANA_TIME_ZONE_NAMES } from './IanaTimeZoneNames';

export class TimeZoneName {
    isValid(name: string): boolean {
        return IANA_TIME_ZONE_NAMES.has(name);
    }
}
