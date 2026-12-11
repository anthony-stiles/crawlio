import { CrawlioFixture, FixtureOverrides, createFixture } from './CrawlioFixture';
import { AslState, StateMachineDefinition, catchOf, itemProcessorStartOf } from './StateMachineDefinition';

const CATCH_ALL = 'States.ALL';

export class ReconcileTableFlow {
    readonly definition: StateMachineDefinition;

    constructor(readonly fixture: CrawlioFixture) {
        this.definition = fixture.definitionOf(fixture.crawlio.reconcileTableStateMachine);
    }

    get planTable(): AslState {
        return this.definition.startState;
    }

    get applyPlanItems(): AslState {
        return this.definition.stateAfter(this.planTable);
    }

    get summarizeRun(): AslState {
        return this.definition.stateAfter(this.applyPlanItems);
    }

    get summarizeFailedRun(): AslState {
        return this.definition.stateNamed(catchOf(this.applyPlanItems, CATCH_ALL).Next);
    }

    get outcomeChoice(): AslState {
        return this.definition.stateAfter(this.summarizeRun);
    }

    get failedOutcome(): AslState {
        return this.definition.stateNamed(this.outcomeChoice.Choices?.[0]?.Next ?? '');
    }

    get successfulOutcome(): AslState {
        return this.definition.stateNamed(this.outcomeChoice.Default ?? '');
    }

    get applyPartition(): AslState {
        return itemProcessorStartOf(this.applyPlanItems);
    }
}

export class ReconcileAllFlow {
    readonly definition: StateMachineDefinition;

    constructor(readonly fixture: CrawlioFixture) {
        this.definition = fixture.definitionOf(fixture.crawlio.reconcileAllStateMachine);
    }

    get listTables(): AslState {
        return this.definition.startState;
    }

    get tableMap(): AslState {
        return this.definition.stateAfter(this.listTables);
    }

    get startReconcileTable(): AslState {
        return itemProcessorStartOf(this.tableMap);
    }
}

export function reconcileTableFlow(overrides: FixtureOverrides = {}): ReconcileTableFlow {
    return new ReconcileTableFlow(createFixture(overrides));
}

export function reconcileAllFlow(overrides: FixtureOverrides = {}): ReconcileAllFlow {
    return new ReconcileAllFlow(createFixture(overrides));
}
