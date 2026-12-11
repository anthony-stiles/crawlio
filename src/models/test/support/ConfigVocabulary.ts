import { CompatibilityReader, DomainEventType, EventOrigin, EvolutionPreset, TableMode } from '../../src';

export interface FilterList {
    readonly name: 'events' | 'origins' | 'modes';
    readonly allowedValues: readonly string[];
    readonly unknownValue: string;
}

export const ALL_EVENT_TYPES: DomainEventType[] = [
    'PartitionAvailable',
    'SchemaChanged',
    'SchemaChangeProposed',
    'SchemaQuarantined',
    'ObjectRejected',
    'PartitionEmptyCandidate',
    'PartitionRemoved',
    'LayoutViolation'
];

export const ALL_EVENT_ORIGINS: EventOrigin[] = ['notification', 'reconcile', 'operator'];

export const ALL_TABLE_MODES: TableMode[] = ['active', 'shadow'];

export const ALL_EVOLUTION_PRESETS: EvolutionPreset[] = ['auto', 'additive', 'manual', 'strict'];

export const NAMED_COMPATIBILITY_READERS: CompatibilityReader[] = ['athena-v3', 'spark-3.5', 'spark-4', 'hive-3'];

export const ALL_COMPATIBILITY_READERS: CompatibilityReader[] = ['unknown', ...NAMED_COMPATIBILITY_READERS];

export const FILTER_LISTS: FilterList[] = [
    { name: 'events', allowedValues: ALL_EVENT_TYPES, unknownValue: 'PartitionExploded' },
    { name: 'origins', allowedValues: ALL_EVENT_ORIGINS, unknownValue: 'webhook' },
    { name: 'modes', allowedValues: ALL_TABLE_MODES, unknownValue: 'passive' }
];
