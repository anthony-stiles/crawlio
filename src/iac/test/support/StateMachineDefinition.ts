import { asText, canonicalForm, JsonObject, JsonValue } from './TemplateJson';

const LAMBDA_INVOKE_RESOURCE_SUFFIX = ':states:::lambda:invoke';
const RESOURCE_REFERENCE = /^\{\{(?:Ref|GetAtt):([^.}]+)/;

export interface AslItemReader {
    readonly Resource: string;
    readonly ReaderConfig?: JsonObject;
    readonly Parameters?: JsonObject;
}

export interface AslItemProcessor {
    readonly ProcessorConfig?: { readonly Mode?: string; readonly ExecutionType?: string };
    readonly StartAt: string;
    readonly States: Readonly<Record<string, AslState>>;
}

export interface AslResultWriter {
    readonly Resource: string;
    readonly Parameters?: JsonObject;
}

export interface AslRetry {
    readonly ErrorEquals: readonly string[];
    readonly IntervalSeconds?: number;
    readonly BackoffRate?: number;
    readonly MaxAttempts?: number;
    readonly MaxDelaySeconds?: number;
    readonly JitterStrategy?: string;
}

export interface AslCatch {
    readonly ErrorEquals: readonly string[];
    readonly ResultPath?: string | null;
    readonly Next: string;
}

export interface AslChoiceRule {
    readonly Variable?: string;
    readonly NumericGreaterThan?: number;
    readonly Next: string;
}

export interface AslState {
    readonly Type: string;
    readonly Resource?: string;
    readonly Parameters?: JsonObject;
    readonly Next?: string;
    readonly End?: boolean;
    readonly OutputPath?: string | null;
    readonly ResultPath?: string | null;
    readonly ItemsPath?: string;
    readonly ItemSelector?: JsonObject;
    readonly ItemBatcher?: JsonObject;
    readonly MaxConcurrency?: number;
    readonly ToleratedFailurePercentage?: number;
    readonly ItemReader?: AslItemReader;
    readonly ItemProcessor?: AslItemProcessor;
    readonly ResultWriter?: AslResultWriter;
    readonly Retry?: readonly AslRetry[];
    readonly Catch?: readonly AslCatch[];
    readonly Choices?: readonly AslChoiceRule[];
    readonly Default?: string;
}

interface AslDocument {
    readonly StartAt: string;
    readonly States: Readonly<Record<string, AslState>>;
}

export class StateMachineDefinition {
    private constructor(private readonly document: AslDocument) {}

    static parse(definitionString: JsonValue): StateMachineDefinition {
        return new StateMachineDefinition(JSON.parse(canonicalForm(definitionString)) as AslDocument);
    }

    get startState(): AslState {
        return this.document.States[this.document.StartAt];
    }

    get states(): AslState[] {
        return Object.values(this.document.States);
    }

    get stateNames(): string[] {
        return Object.keys(this.document.States);
    }

    get allStates(): AslState[] {
        return flattenStates(this.document.States);
    }

    stateAfter(state: AslState): AslState {
        if (state.Next === undefined) {
            throw new Error(`Expected a state to follow ${JSON.stringify(state)}`);
        }

        return this.stateNamed(state.Next);
    }

    stateNamed(name: string): AslState {
        const state = this.document.States[name];
        if (state === undefined) {
            throw new Error(`The definition has no state named ${name}`);
        }

        return state;
    }
}

function flattenStates(states: Readonly<Record<string, AslState>>): AslState[] {
    return Object.values(states).flatMap((state) => [state, ...flattenStates(state.ItemProcessor?.States ?? {})]);
}

export function processorStateNamed(state: AslState, name: string): AslState {
    const processedState = state.ItemProcessor?.States[name];
    if (processedState === undefined) {
        throw new Error(`Expected the item processor of ${JSON.stringify(state)} to have a state named ${name}`);
    }

    return processedState;
}

export function catchOf(state: AslState, error: string): AslCatch {
    const matching = (state.Catch ?? []).filter((entry) => entry.ErrorEquals.includes(error));
    if (matching.length !== 1) {
        throw new Error(`Expected exactly one catch for ${error} in ${JSON.stringify(state)} but found ${matching.length}`);
    }

    return matching[0];
}

export function itemProcessorStartOf(state: AslState): AslState {
    const processor = state.ItemProcessor;
    if (processor === undefined) {
        throw new Error(`Expected an item processor in ${JSON.stringify(state)}`);
    }

    return processor.States[processor.StartAt];
}

export function isLambdaInvocation(state: AslState): boolean {
    return state.Type === 'Task' && (state.Resource ?? '').endsWith(LAMBDA_INVOKE_RESOURCE_SUFFIX);
}

export function invokedFunctionIdOf(state: AslState): string | undefined {
    return referencedResourceIdOf(state.Parameters, 'FunctionName');
}

export function startedStateMachineIdOf(state: AslState): string | undefined {
    return referencedResourceIdOf(state.Parameters, 'StateMachineArn');
}

function referencedResourceIdOf(parameters: JsonObject | undefined, parameterName: string): string | undefined {
    return RESOURCE_REFERENCE.exec(asText(parameters?.[parameterName]))?.[1];
}
