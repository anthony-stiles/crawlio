import schema from '../schema/crawlio-config.schema.json';

export interface TableLocation {
    readonly index: number;
    readonly uri: string;
}

const URI_SHAPE = new RegExp(schema.$defs.S3Prefix.pattern, 'u');

export class TableLocations {
    in(input: unknown): readonly TableLocation[] {
        return this.tablesIn(input).flatMap((table, index) => this.locationOf(table, index));
    }

    private tablesIn(input: unknown): readonly unknown[] {
        if (!this.hasProperty(input, 'tables')) {
            return [];
        }
        const tables = input.tables;

        return Array.isArray(tables) ? tables : [];
    }

    private locationOf(table: unknown, index: number): readonly TableLocation[] {
        if (!this.hasProperty(table, 'location')) {
            return [];
        }
        const uri = table.location;

        return typeof uri === 'string' && URI_SHAPE.test(uri) ? [{ index, uri }] : [];
    }

    private hasProperty<Name extends string>(value: unknown, name: Name): value is Record<Name, unknown> {
        return typeof value === 'object' && value !== null && name in value;
    }
}
