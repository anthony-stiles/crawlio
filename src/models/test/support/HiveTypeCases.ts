export interface HiveTypeCase {
    readonly description: string;
    readonly type: string;
}

export interface HiveTypeGroup {
    readonly name: string;
    readonly cases: readonly HiveTypeCase[];
}

export type NestingForm = 'array' | 'map' | 'struct';

interface TypeAlias {
    readonly alias: string;
    readonly primitive: string;
}

export const MAXIMUM_NESTING = 100;

export const NESTING_FORMS: NestingForm[] = ['array', 'map', 'struct'];

const PRIMITIVE_NAMES: string[] = [
    'boolean',
    'tinyint',
    'smallint',
    'int',
    'bigint',
    'float',
    'double',
    'string',
    'binary',
    'date',
    'timestamp'
];

const PRIMITIVE_ALIASES: TypeAlias[] = [
    { alias: 'integer', primitive: 'int' },
    { alias: 'long', primitive: 'bigint' },
    { alias: 'short', primitive: 'smallint' },
    { alias: 'byte', primitive: 'tinyint' },
    { alias: 'real', primitive: 'float' }
];

const OPENING_OF: Record<NestingForm, string> = {
    array: 'array<',
    map: 'map<string,',
    struct: 'struct<field:'
};

function typeCase(description: string, type: string): HiveTypeCase {
    return { description, type };
}

export function nestedType(form: NestingForm, depth: number): string {
    return `${OPENING_OF[form].repeat(depth)}int${'>'.repeat(depth)}`;
}

export function mixedNestedType(depth: number): string {
    const openings = Array.from({ length: depth }, (_, level) => OPENING_OF[NESTING_FORMS[level % NESTING_FORMS.length]]);

    return `${openings.join('')}int${'>'.repeat(depth)}`;
}

export function structWithFields(fieldCount: number): string {
    const fields = Array.from({ length: fieldCount }, (_, index) => `field_${index}:array<int>`);

    return `struct<${fields.join(',')}>`;
}

export const ACCEPTED_TYPE_GROUPS: HiveTypeGroup[] = [
    {
        name: 'primitive types',
        cases: [
            ...PRIMITIVE_NAMES.map((name) => typeCase(`the primitive ${name}`, name)),
            ...PRIMITIVE_ALIASES.map(({ alias, primitive }) => typeCase(`${alias} as an alias of ${primitive}`, alias))
        ]
    },
    {
        name: 'type names in any case',
        cases: [
            typeCase('an uppercase primitive', 'INT'),
            typeCase('an uppercase alias', 'INTEGER'),
            typeCase('a capitalised primitive', 'Boolean'),
            typeCase('a capitalised alias', 'Real'),
            typeCase('a primitive in alternating case', 'sTrInG'),
            typeCase('an uppercase decimal', 'DECIMAL(10,2)'),
            typeCase('an uppercase decimal without parameters', 'DECIMAL'),
            typeCase('a capitalised char', 'Char(5)'),
            typeCase('a varchar in mixed case', 'VarChar(5)'),
            typeCase('a capitalised array of a capitalised element', 'Array<String>'),
            typeCase('an uppercase array', 'ARRAY<INT>'),
            typeCase('a capitalised map', 'Map<String,Int>'),
            typeCase('an uppercase struct keeping its field name', 'STRUCT<Name:String>')
        ]
    },
    {
        name: 'decimal types',
        cases: [
            typeCase('a decimal without parameters', 'decimal'),
            typeCase('a decimal with only a precision', 'decimal(10)'),
            typeCase('the smallest precision', 'decimal(1)'),
            typeCase('the largest precision', 'decimal(38)'),
            typeCase('a precision and a scale', 'decimal(10,2)'),
            typeCase('a scale of zero', 'decimal(5,0)'),
            typeCase('the smallest precision with no scale', 'decimal(1,0)'),
            typeCase('the smallest precision with a scale equal to it', 'decimal(1,1)'),
            typeCase('the largest precision with no scale', 'decimal(38,0)'),
            typeCase('the largest precision with a scale equal to it', 'decimal(38,38)'),
            typeCase('a scale equal to the precision', 'decimal(5,5)'),
            typeCase('numbers with leading zeros', 'decimal(010,02)')
        ]
    },
    {
        name: 'char and varchar types',
        cases: [
            typeCase('the smallest char', 'char(1)'),
            typeCase('a char of 255 characters', 'char(255)'),
            typeCase('the smallest varchar', 'varchar(1)'),
            typeCase('a varchar of 65535 characters', 'varchar(65535)'),
            typeCase('a varchar of the largest 32 bit length', 'varchar(2147483647)'),
            typeCase('a length beyond 64 bits', 'char(99999999999999999999)'),
            typeCase('a length with leading zeros', 'char(0001)')
        ]
    },
    {
        name: 'array, map and struct types',
        cases: [
            typeCase('an array of a primitive', 'array<string>'),
            typeCase('an array of arrays', 'array<array<int>>'),
            typeCase('an array of decimals', 'array<decimal(10,2)>'),
            typeCase('an array of varchars', 'array<varchar(20)>'),
            typeCase('an array of structs', 'array<struct<a:int>>'),
            typeCase('an array of aliases', 'array<integer>'),
            typeCase('a map of primitives', 'map<string,int>'),
            typeCase('a map to arrays', 'map<int,array<string>>'),
            typeCase('a map of maps', 'map<string,map<string,bigint>>'),
            typeCase('a map with parameterised types', 'map<varchar(10),decimal(5,2)>'),
            typeCase('a map of aliases', 'map<long,short>'),
            typeCase('a struct with one field', 'struct<a:int>'),
            typeCase('a struct with two fields', 'struct<a:int,b:string>'),
            typeCase('a struct with an array field', 'struct<code:string,tags:array<string>>'),
            typeCase('a struct with aliased fields', 'struct<a:byte,b:real>'),
            typeCase('structs inside structs', 'struct<a:struct<b:struct<c:int>>>'),
            typeCase('the same field name at different levels', 'struct<a:int,b:struct<a:int>>'),
            typeCase('the same field name in an array of structs', 'struct<a:int,b:array<struct<a:string>>>'),
            typeCase('the same field name in two sibling structs', 'struct<a:struct<x:int>,b:struct<x:int>>'),
            typeCase('field names that are type names', 'struct<int:int,array:array<int>,struct:string,decimal:decimal(5,2)>'),
            typeCase('field names with digits, underscores and dollar signs', 'struct<_a1:int,b$2:string,c_d:int>'),
            typeCase('field names in mixed case', 'struct<FirstName:string,lastName:string>'),
            typeCase('field names that are numbers', 'struct<1:int,2:string>'),
            typeCase('field names that are numbers with different spellings', 'struct<01:int,1:int>'),
            typeCase('a struct with two hundred fields', structWithFields(200)),
            typeCase('sibling fields that are each at the nesting limit', `struct<a:${nestedType('array', MAXIMUM_NESTING - 1)},b:${nestedType('array', MAXIMUM_NESTING - 1)}>`),
            typeCase('a map whose key and value are each at the nesting limit', `map<${nestedType('array', MAXIMUM_NESTING - 1)},${nestedType('array', MAXIMUM_NESTING - 1)}>`)
        ]
    },
    {
        name: 'whitespace around tokens',
        cases: [
            typeCase('a leading space', ' int'),
            typeCase('a trailing space', 'int '),
            typeCase('tabs and line breaks on both sides', '\t\n int \r\n'),
            typeCase('form feeds and vertical tabs on both sides', '\f\vint\v\f'),
            typeCase('spaces around the angle brackets of an array', 'array < int >'),
            typeCase('tabs and line breaks inside an array', 'array<\tint\n>'),
            typeCase('form feeds and vertical tabs inside a map', 'map<\vstring\f,\vint\f>'),
            typeCase('form feeds and vertical tabs inside a decimal', 'decimal(\f10\v,\f2)'),
            typeCase('spaces around every token of a decimal', 'decimal ( 10 , 2 )'),
            typeCase('spaces inside the parentheses of a decimal', 'decimal( 10 , 2 )'),
            typeCase('spaces around the number of a char', 'char ( 5 )'),
            typeCase('spaces around the parts of a map', 'map< string , int >'),
            typeCase('spaces around every token of a struct', 'struct< a : int , b : string >'),
            typeCase('a struct spread over several lines', 'struct<a:int,\n    b:string\n>'),
            typeCase('a hundred thousand spaces in front of a type', `${' '.repeat(100000)}int`),
            typeCase('a hundred thousand spaces after a type', `array<int>${' '.repeat(100000)}`)
        ]
    },
    {
        name: 'char and varchar lengths without an upper bound',
        cases: [
            typeCase('a char of 256 characters', 'char(256)'),
            typeCase('a varchar of 65536 characters', 'varchar(65536)'),
            typeCase('a char with 4300 digits in its length', `char(1${'0'.repeat(4299)})`),
            typeCase('a varchar with 4300 digits in its length', `varchar(1${'0'.repeat(4299)})`),
            typeCase('a char with 4300 digits of mostly leading zeros', `char(${'0'.repeat(4299)}1)`)
        ]
    },
    {
        name: 'map keys of any type',
        cases: [
            typeCase('an array as the key of a map', 'map<array<int>,int>'),
            typeCase('a struct as the key of a map', 'map<struct<a:int>,int>'),
            typeCase('a map as the key of a map', 'map<map<int,int>,int>'),
            typeCase('a decimal as the key of a map', 'map<decimal(10,2),array<int>>'),
            typeCase('a char as the key and a varchar as the value of a map', 'map<char(3),varchar(3)>')
        ]
    },
    {
        name: 'struct field names built from word characters',
        cases: [
            typeCase('a field named only by an underscore', 'struct<_:int>'),
            typeCase('a field with a dollar sign inside its name', 'struct<a$b:int>'),
            typeCase('a field name of ASCII digits only', 'struct<12:int>'),
            typeCase('a field name with a very long run of letters', `struct<${'a'.repeat(100000)}:int>`)
        ]
    }
];

export const REJECTED_TYPE_GROUPS: HiveTypeGroup[] = [
    {
        name: 'empty types',
        cases: [
            typeCase('an empty type', ''),
            typeCase('spaces only', '   '),
            typeCase('a tab and a line feed only', '\t\n'),
            typeCase('a non-breaking space only', '\u00a0'),
            typeCase('an ideographic space only', '\u3000'),
            typeCase('a line separator only', '\u2028')
        ]
    },
    {
        name: 'unknown type names',
        cases: [
            typeCase('a primitive with a digit appended', 'integer2'),
            typeCase('a name that is no type', 'unknowntype'),
            typeCase('a plural primitive', 'strings'),
            typeCase('an unknown name with a digit', 'int2'),
            typeCase('text', 'text'),
            typeCase('varchar2', 'varchar2'),
            typeCase('number', 'number'),
            typeCase('datetime', 'datetime'),
            typeCase('bool', 'bool'),
            typeCase('a primitive with an underscore appended', 'string_'),
            typeCase('a primitive with a dollar sign appended', 'int$'),
            typeCase('a primitive with an underscore in front', '_int'),
            typeCase('tinyint with a digit appended', 'tinyint1'),
            typeCase('a union type', 'uniontype<int,string>'),
            typeCase('two words that name a type in SQL', 'double precision'),
            typeCase('a timestamp with a time zone', 'timestamp with time zone'),
            typeCase('an unsigned integer', 'bigint unsigned'),
            typeCase('interval', 'interval'),
            typeCase('void', 'void'),
            typeCase('null', 'null')
        ]
    },
    {
        name: 'parameters on types that take none',
        cases: [
            typeCase('a timestamp with a precision', 'timestamp(3)'),
            typeCase('an int with a width', 'int(10)'),
            typeCase('a string with a length', 'string(10)'),
            typeCase('a date with a number', 'date(1)'),
            typeCase('a boolean with empty parentheses', 'boolean()'),
            typeCase('a binary with a length', 'binary(2)'),
            typeCase('a float with a precision and scale', 'float(10,2)'),
            typeCase('a double with a precision', 'double(5)')
        ]
    },
    {
        name: 'decimal types out of range or malformed',
        cases: [
            typeCase('a precision of zero', 'decimal(0)'),
            typeCase('a precision and scale of zero', 'decimal(0,0)'),
            typeCase('a precision above 38', 'decimal(39)'),
            typeCase('a precision above 38 with a scale', 'decimal(39,0)'),
            typeCase('a scale above the precision', 'decimal(5,6)'),
            typeCase('a scale one above a precision of one', 'decimal(1,2)'),
            typeCase('a scale above the largest precision', 'decimal(38,39)'),
            typeCase('a precision beyond 64 bits', 'decimal(99999999999999999999)'),
            typeCase('a scale beyond 64 bits', 'decimal(10,99999999999999999999)'),
            typeCase('three parameters', 'decimal(10,2,1)'),
            typeCase('empty parentheses', 'decimal()'),
            typeCase('a missing scale after the comma', 'decimal(10,)'),
            typeCase('a missing precision before the comma', 'decimal(,2)'),
            typeCase('a missing closing parenthesis after the precision', 'decimal(10'),
            typeCase('a missing closing parenthesis after the scale', 'decimal(10,2'),
            typeCase('a precision without parentheses', 'decimal 10'),
            typeCase('a missing comma between the numbers', 'decimal(10 2)'),
            typeCase('a precision that is a word', 'decimal(a)'),
            typeCase('a scale that is a word', 'decimal(10,b)'),
            typeCase('a negative precision', 'decimal(-1)'),
            typeCase('a fractional precision', 'decimal(1.5)'),
            typeCase('a fractional number in place of the comma', 'decimal(10.2)'),
            typeCase('a precision with a plus sign', 'decimal(+5)'),
            typeCase('a precision in exponent notation', 'decimal(1e2)'),
            typeCase('a colon in place of the comma', 'decimal(10:2)'),
            typeCase('angle brackets in place of parentheses', 'decimal<10,2>')
        ]
    },
    {
        name: 'char and varchar types out of range or malformed',
        cases: [
            typeCase('a varchar without a length', 'varchar'),
            typeCase('a char without a length', 'char'),
            typeCase('a char with empty parentheses', 'char()'),
            typeCase('a char of zero characters', 'char(0)'),
            typeCase('a varchar of zero characters', 'varchar(0)'),
            typeCase('a length of several zeros', 'char(00)'),
            typeCase('a negative length', 'char(-1)'),
            typeCase('a length that is a word', 'char(a)'),
            typeCase('a fractional length', 'varchar(1.5)'),
            typeCase('two lengths', 'char(1,2)'),
            typeCase('a missing closing parenthesis', 'char(5'),
            typeCase('a length without parentheses', 'char 5'),
            typeCase('angle brackets in place of parentheses', 'char<5>')
        ]
    },
    {
        name: 'malformed array types',
        cases: [
            typeCase('an array without an element type', 'array'),
            typeCase('an array with empty angle brackets', 'array<>'),
            typeCase('an array missing its closing bracket', 'array<int'),
            typeCase('an array with an extra closing bracket', 'array<int>>'),
            typeCase('an array with two element types', 'array<int,int>'),
            typeCase('an array with parentheses in place of angle brackets', 'array(int)'),
            typeCase('an array of an unknown type', 'array<unknowntype>'),
            typeCase('an array of an array without an element', 'array<array>'),
            typeCase('an element type after the array', 'array int'),
            typeCase('angle brackets without an array', '<int>'),
            typeCase('a type after a complete array', 'array<int> int'),
            typeCase('a word glued to a complete array', 'array<int>x')
        ]
    },
    {
        name: 'malformed map types',
        cases: [
            typeCase('a map without type arguments', 'map'),
            typeCase('a map with empty angle brackets', 'map<>'),
            typeCase('a map with only a key type', 'map<string>'),
            typeCase('a map without a value type after the comma', 'map<string,>'),
            typeCase('a map without a key type before the comma', 'map<,int>'),
            typeCase('a map with three type arguments', 'map<string,int,int>'),
            typeCase('a map with a space in place of the comma', 'map<string int>'),
            typeCase('a map with a colon in place of the comma', 'map<string:int>'),
            typeCase('a map with a semicolon in place of the comma', 'map<string;int>'),
            typeCase('a map missing its closing bracket', 'map<string,int'),
            typeCase('a map with an unknown value type', 'map<string,unknowntype>'),
            typeCase('a map with an unknown key type', 'map<unknowntype,int>')
        ]
    },
    {
        name: 'malformed struct types',
        cases: [
            typeCase('a struct without fields in angle brackets', 'struct'),
            typeCase('a struct with empty angle brackets', 'struct<>'),
            typeCase('a field without a name', 'struct<:int>'),
            typeCase('a field without a type or a colon', 'struct<a>'),
            typeCase('a field without a type after the colon', 'struct<a:>'),
            typeCase('a struct missing its closing bracket', 'struct<a:int'),
            typeCase('a struct with a trailing comma', 'struct<a:int,>'),
            typeCase('a struct with a field that has no type', 'struct<a:int,b>'),
            typeCase('a field with a space in place of the colon', 'struct<a int>'),
            typeCase('two fields without a comma', 'struct<a:int b:int>'),
            typeCase('a struct with an extra closing bracket', 'struct<a:int>>'),
            typeCase('a field name that is an angle bracket', 'struct<<:int>'),
            typeCase('a field name that is a parenthesis', 'struct<(:int>'),
            typeCase('a field with a doubled colon', 'struct<a::int>'),
            typeCase('a field of an unknown type', 'struct<a:unknowntype>'),
            typeCase('a field name with a hyphen', 'struct<a-b:int>'),
            typeCase('a field name with a dot', 'struct<a.b:int>'),
            typeCase('a field name starting with a dollar sign', 'struct<$a:int>'),
            typeCase('a field name starting with a digit and continuing with a letter', 'struct<1a:int>'),
            typeCase('a field name in single quotes', 'struct<\'a\':int>'),
            typeCase('a field name in double quotes', 'struct<"a":int>'),
            typeCase('a field name in backticks', 'struct<`a`:int>'),
            typeCase('a word glued to a complete struct', 'struct<a:int>x')
        ]
    },
    {
        name: 'duplicate struct fields',
        cases: [
            typeCase('the same field name twice', 'struct<a:int,a:string>'),
            typeCase('field names that differ only in case', 'struct<a:int,A:string>'),
            typeCase('longer field names that differ only in case', 'struct<Name:int,nAME:int>'),
            typeCase('a repeat after other fields', 'struct<a:int,b:int,a:int>'),
            typeCase('the same numeric field name twice', 'struct<1:int,1:string>'),
            typeCase('a repeat inside a nested struct', 'struct<a:struct<b:int,B:int>>'),
            typeCase('a repeat inside the struct of an array', 'array<struct<a:int,A:int>>'),
            typeCase('a repeat inside the struct of a map value', 'map<string,struct<a:int,a:int>>')
        ]
    },
    {
        name: 'characters outside the type grammar',
        cases: [
            typeCase('an exclamation mark', 'string!'),
            typeCase('a semicolon', 'int;'),
            typeCase('a hyphen', 'int-'),
            typeCase('a dot', 'int.'),
            typeCase('a trailing comma', 'int,'),
            typeCase('a colon', 'int:'),
            typeCase('a closing angle bracket', 'int>'),
            typeCase('an opening angle bracket', '<int'),
            typeCase('parentheses around a type', '(int)'),
            typeCase('a closing parenthesis', 'int)'),
            typeCase('two types in a row', 'int int'),
            typeCase('two types with a comma', 'int,int'),
            typeCase('a type in double quotes', '"int"'),
            typeCase('a type in backticks', '`int`'),
            typeCase('a trailing semicolon after an array', 'array<int>;'),
            typeCase('a trailing null character', 'int\u0000'),
            typeCase('a trailing zero width space', 'int\u200b'),
            typeCase('a leading byte order mark', '\ufeffint'),
            typeCase('a trailing Mongolian vowel separator', 'int\u180e'),
            typeCase('a letter with a diacritic', 'k\u00f6ln'),
            typeCase('a primitive followed by a letter with a diacritic', 'int\u00f6'),
            typeCase('a Cyrillic letter that looks like a Latin one', 'in\u0442'),
            typeCase('an emoji after a primitive', 'int\u{1f600}'),
            typeCase('an emoji as a struct field name', 'struct<\u{1f600}:int>'),
            typeCase('a lone high surrogate after a primitive', 'int\ud800'),
            typeCase('a lone low surrogate inside a struct field name', 'struct<a\udc00:int>'),
            typeCase('a combining accent after a primitive', 'int\u0301'),
            typeCase('a fullwidth letter in a primitive', 'in\uff54'),
            typeCase('a fullwidth angle bracket', 'array\uff1cint\uff1e'),
            typeCase('a fullwidth comma in a map', 'map<string\uff0cint>'),
            typeCase('a fullwidth parenthesis in a decimal', 'decimal\uff0810\uff09')
        ]
    },
    {
        name: 'numbers longer than 4300 digits',
        cases: [
            typeCase('a char length of 4301 digits', `char(1${'0'.repeat(4300)})`),
            typeCase('a varchar length of 4301 digits', `varchar(1${'0'.repeat(4300)})`),
            typeCase('a char length of 4301 digits that are mostly leading zeros', `char(${'0'.repeat(4300)}1)`),
            typeCase('a decimal precision of 4301 digits that are mostly leading zeros', `decimal(${'0'.repeat(4300)}1)`),
            typeCase('a decimal scale of 4301 digits that are mostly leading zeros', `decimal(1,${'0'.repeat(4300)}1)`)
        ]
    },
    {
        name: 'SQL spellings that Hive does not know',
        cases: [
            typeCase('dec with a precision and scale', 'dec(10,2)'),
            typeCase('numeric with a precision and scale', 'numeric(10,2)'),
            typeCase('numeric', 'numeric'),
            typeCase('int4', 'int4'),
            typeCase('float8', 'float8'),
            typeCase('str', 'str'),
            typeCase('interval year to month', 'interval_year_month'),
            typeCase('a timestamp with a local time zone', 'timestamp with local time zone')
        ]
    },
    {
        name: 'commas and separators that do not belong',
        cases: [
            typeCase('an array with a trailing comma', 'array<int,>'),
            typeCase('an array holding only a space', 'array< >'),
            typeCase('a map with a trailing comma after its value', 'map<string,int,>'),
            typeCase('a struct field separated by a semicolon', 'struct<a:int;b:int>'),
            typeCase('a struct field name with a letter that has a diacritic', 'struct<\u00e4:int>'),
            typeCase('a struct field name with a Cyrillic letter', 'struct<\u0442:int>')
        ]
    },
    {
        name: 'numbers that are not decimal digits',
        cases: [
            typeCase('a superscript digit as a length', 'char(\u00b2)'),
            typeCase('a circled digit as a precision', 'decimal(\u2460)'),
            typeCase('a vulgar fraction as a length', 'char(\u00bd)'),
            typeCase('a Roman numeral as a length', 'char(\u2166)'),
            typeCase('an Arabic-Indic precision of 39', 'decimal(\u0663\u0669)'),
            typeCase('an Arabic-Indic precision of zero', 'decimal(\u0660)'),
            typeCase('an Arabic-Indic scale above the precision', 'decimal(\u0665,\u0666)'),
            typeCase('an Arabic-Indic char length of zero', 'char(\u0660)'),
            typeCase('an Arabic-Indic number followed by a letter', 'decimal(\u0661a)')
        ]
    },
    {
        name: 'numbers written with non-ASCII digits',
        cases: [
            typeCase('an Arabic-Indic precision and scale', 'decimal(\u0661\u0660,\u0662)'),
            typeCase('a fullwidth precision and scale', 'decimal(\uff11\uff10,\uff12)'),
            typeCase('a fullwidth precision', 'decimal(\uff11\uff10)'),
            typeCase('a precision and scale of mathematical digits beyond the basic plane', 'decimal(\u{1d7cf}\u{1d7ce},\u{1d7d0})'),
            typeCase('a precision mixing ASCII and Arabic-Indic digits', 'decimal(1\u0660)'),
            typeCase('a char length mixing an ASCII digit before an Arabic-Indic one', 'char(1\u0663)'),
            typeCase('a char length mixing an Arabic-Indic digit before an ASCII one', 'char(\u06631)'),
            typeCase('the largest precision and scale in Arabic-Indic digits', 'decimal(\u0663\u0668,\u0663\u0668)'),
            typeCase('an ASCII precision with an Arabic-Indic scale', 'decimal(10,\u0662)'),
            typeCase('an Arabic-Indic scale inside a struct field', 'struct<a:decimal(10,\u0662)>'),
            typeCase('an Arabic-Indic char length', 'char(\u0663)'),
            typeCase('an Arabic-Indic varchar length of two digits', 'varchar(\u0661\u0660)'),
            typeCase('an Arabic-Indic varchar length of three digits', 'varchar(\u0662\u0665\u0665)'),
            typeCase('a fullwidth char length of two digits', 'char(\uff11\uff10)'),
            typeCase('a Devanagari varchar length', 'varchar(\u0967)'),
            typeCase('an Arabic-Indic field name', 'struct<\u0661:int>'),
            typeCase('a field name ending in an Arabic-Indic digit', 'struct<a\u0661:int>'),
            typeCase('field names that are the same number in different scripts', 'struct<1:int,\u0661:string>')
        ]
    },
    {
        name: 'non-ASCII whitespace around or inside a type',
        cases: [
            typeCase('a leading non-breaking space', '\u00a0int'),
            typeCase('a trailing non-breaking space', 'int\u00a0'),
            typeCase('non-breaking and ideographic spaces on both sides', '\u00a0int\u3000'),
            typeCase('em quads on both sides', '\u2003string\u2003'),
            typeCase('file and unit separators on both sides', '\u001cint\u001f'),
            typeCase('a trailing group separator', 'int\u001d'),
            typeCase('a leading record separator', '\u001eint'),
            typeCase('a next line character and a line separator', '\u0085int\u2028'),
            typeCase('a trailing paragraph separator after an array', 'array<int>\u2029'),
            typeCase('an Ogham space mark in front', '\u1680int'),
            typeCase('a narrow no-break space after', 'int\u202f'),
            typeCase('a medium mathematical space after', 'int\u205f'),
            typeCase('a thin space in front', '\u2009int'),
            typeCase('Unicode spaces inside an array', 'array\u00a0<\u3000int\u2003>'),
            typeCase('a non-breaking space inside a decimal', 'decimal(10,\u00a02)'),
            typeCase('an ideographic space between a map key and its comma', 'map<string\u3000,int>'),
            typeCase('a line separator between struct fields', 'struct<a:int,\u2028b:string>'),
            typeCase('a non-breaking space between a field name and its colon', 'struct<a\u00a0:int>')
        ]
    }
];
