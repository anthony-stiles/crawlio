export interface Scope {
    readonly name: string;
    readonly path: string;
}

export const SCOPES: Scope[] = [
    { name: 'defaults', path: '/defaults' },
    { name: 'a table', path: '/tables/0' }
];
